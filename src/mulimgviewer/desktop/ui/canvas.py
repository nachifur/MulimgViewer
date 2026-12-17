"""Native canvas, pointer gestures, and viewport controls."""
from collections import OrderedDict
import math
import traceback
import wx
from ...src.canvas import DISPLAY_TILE_SIZE, display_tile
from ...src.localization import tr
from ...src.utils import get_resource_path

# wx tiled display
class TiledImageCanvas(wx.Panel):
    tile_size=DISPLAY_TILE_SIZE
    cache_limit=8*1024**2

    def __init__(self,parent,viewport,image,scale=1.0, *, viewport_backed=None, bitmap=None):
        super().__init__(parent)
        self.viewport=viewport
        self.tiles=OrderedDict()
        self.tile_bytes=0
        self.SetBackgroundStyle(wx.BG_STYLE_PAINT)
        self.Bind(wx.EVT_PAINT,self._paint)
        self.display_scale=scale
        self.viewport_backed=(round(max(image.size)*scale)>32767
                              if viewport_backed is None else viewport_backed)
        self._synced_origin = None
        self.SetImage(image, bitmap)
        if self.viewport_backed:
            viewport.Bind(wx.EVT_SCROLLWIN,self._viewport_changed)
            viewport.Bind(wx.EVT_SIZE,self._viewport_changed)
            viewport.Bind(wx.EVT_PAINT,self._viewport_painted)
            self.Bind(wx.EVT_WINDOW_DESTROY,self._destroy_viewport_bindings)

    def _destroy_viewport_bindings(self,event):
        if event.GetEventObject() is self and self.viewport and not self.viewport.IsBeingDeleted():
            self.viewport.Unbind(wx.EVT_SCROLLWIN,handler=self._viewport_changed)
            self.viewport.Unbind(wx.EVT_SIZE,handler=self._viewport_changed)
            self.viewport.Unbind(wx.EVT_PAINT,handler=self._viewport_painted)
        event.Skip()

    def _viewport_changed(self,event):
        # ScrolledWindow moves children before the scroll event completes.
        wx.CallAfter(self._sync_viewport)
        event.Skip()

    def _viewport_painted(self,event):
        # The scroll position may change without wx moving this child or
        # sending EVT_SCROLLWIN (for example when analog wheel input pans).
        if self.image_origin() != self._synced_origin or self.GetPosition() != (0,0):
            wx.CallAfter(self._sync_viewport)
        event.Skip()

    def _sync_viewport(self):
        if not self or not self.viewport:return
        self._synced_origin = self.image_origin()
        self.SetPosition((0,0))
        self.SetSize(self.viewport.GetClientSize())
        self.Refresh(False)
        self.Update()

    def image_origin(self):
        return self.viewport.CalcUnscrolledPosition((0,0)) if self.viewport_backed else wx.Point(0,0)

    def image_point(self, point):
        point = point + self.image_origin()
        return wx.Point(math.floor(point.x / self.display_scale), math.floor(point.y / self.display_scale))

    def bind_image_mouse(self,event_type,handler):
        def logical_event(event):
            if self.viewport_backed or self.display_scale != 1:
                event=wx.MouseEvent(event)
                event.SetPosition(self.image_point(event.GetPosition()))
                # A viewport-backed child also receives clicks in the blank
                # margin. Keep release and captured motion for drags exiting it.
                if event_type in (wx.EVT_LEFT_DOWN, wx.EVT_LEFT_DCLICK):
                    x, y = event.GetPosition()
                    if not (0 <= x < self.image.width and 0 <= y < self.image.height):
                        return
            handler(event)
        self.Bind(event_type,logical_event)

    def GetBitmap(self):
        return self.bitmap

    def SetImage(self, image, bitmap=None):
        # A small video page can use a single ready bitmap. Larger canvases
        # still materialize just the visible tiles from the immutable frame.
        self.image=image
        self.bitmap=bitmap
        self.tiles.clear();self.tile_bytes=0
        self.Refresh(False)

    def _tile(self,x,y):
        key=x,y
        if key in self.tiles:
            self.tiles.move_to_end(key)
            return self.tiles[key][0]
        with display_tile(self.image, x, y) as crop:
            amount = crop.width * crop.height * 4
            converted=None
            try:
                rgba=crop
                if crop.mode!='RGBA':converted=rgba=crop.convert('RGBA')
                bitmap=wx.Bitmap.FromBufferRGBA(rgba.width,rgba.height,rgba.tobytes())
            finally:
                if converted is not None:converted.close()
        if not bitmap.IsOk():raise RuntimeError('Cannot allocate a display tile')
        while self.tiles and self.tile_bytes+amount>self.cache_limit:
            _,(_,old)=self.tiles.popitem(last=False);self.tile_bytes-=old
        self.tiles[key]=bitmap,amount;self.tile_bytes+=amount
        return bitmap

    def visible_rect(self):
        # A native child can be much larger than the viewport. Never allocate
        # an AutoBufferedPaintDC of the whole child, or visit invisible tiles.
        origin=(self.image_origin() if self.viewport_backed else
                self.ScreenToClient(self.viewport.ClientToScreen((0,0))))
        return wx.Rect(origin,self.viewport.GetClientSize()).Intersect(wx.Rect(0,0,max(1,round(self.image.width*self.display_scale)),max(1,round(self.image.height*self.display_scale))))

    def visible_screen_rect(self):
        rect = self.visible_rect()
        origin = self.image_origin()
        rect.Offset(self.ClientToScreen((0, 0)) - origin)
        return rect

    def _paint(self,event):
        origin=self.image_origin()
        update=self.GetUpdateRegion().GetBox()
        update.Offset(origin)
        visible=self.visible_rect().Intersect(update)
        # BeginPaint validates the native update region on Windows. Capture
        # it before constructing PaintDC, otherwise repaint can look empty.
        dc=wx.PaintDC(self)
        dc.SetBackground(wx.Brush(self.GetBackgroundColour()))
        if self.viewport_backed:
            # The child spans the viewport. A shorter replacement can leave
            # pixels from the old frame beyond the new image's clipping box.
            dc.Clear()
        if visible.IsEmpty():return
        try:
            local=wx.Rect(visible)
            local.Offset(-origin.x,-origin.y)
            with wx.DCClipper(dc,local):
                if not self.viewport_backed:
                    dc.Clear()
                step=self.tile_size
                scale=self.display_scale
                dc.SetDeviceOrigin(-origin.x,-origin.y)
                dc.SetUserScale(scale,scale)
                if self.bitmap is not None:
                    dc.DrawBitmap(self.bitmap, 0, 0, True)
                    return
                for y in range(int(visible.y/scale)//step*step,min(self.image.height, math.ceil((visible.y+visible.height)/scale)),step):
                    for x in range(int(visible.x/scale)//step*step,min(self.image.width, math.ceil((visible.x+visible.width)/scale)),step):
                        dc.DrawBitmap(self._tile(x,y),x,y,True)
        except (RuntimeError,MemoryError) as error:
            # Do not let an OS graphics allocation error escape an EVT_PAINT
            # callback or trigger a perpetual refresh/redecode loop.
            dc.DrawText(f'Display unavailable: {error}',visible.x-origin.x,visible.y-origin.y)


class CanvasControlsMixin:
    def _present_box_edit(self, result):
        if result.changed:
            if result.box_position is not None:
                self.box_position.SetSelection(result.box_position)
            if result.manual_colour:
                self.checkBox_auto_draw_color.SetValue(False)
            self.show_img(submitted=True)

    def delete_box(self, event):
        selected = self.select_img_box.Value
        result = self.session.delete_canvas_boxes(selected_only=selected)
        self._present_box_edit(result)

    def _move_view(self, dx, dy):
        accelerated = self.accelerated_canvas
        if self.select_img_box.Value:
            if self.session.move_canvas_box(dx, dy, accelerated=accelerated):
                self.show_img(submitted=True)
        else:
            self._scroll_canvas(dx, dy)

    def _scroll_canvas(self, dx, dy):
        speed = self.session.canvas_move_step(self.accelerated_canvas)
        x, y = self.scrolledWindow_img.GetViewStart()
        self._scroll_canvas_to(max(0, x + dx * speed), max(0, y + dy * speed))

    def _scroll_canvas_to(self, x, y):
        viewport = self.scrolledWindow_img
        previous = viewport.GetViewStart()
        viewport.Scroll(x, y)
        if viewport.GetViewStart() == previous:
            return
        canvas = getattr(self, 'img_last', None)
        if isinstance(canvas, TiledImageCanvas) and canvas.viewport_backed:
            canvas._sync_viewport()
        elif canvas:
            canvas.Refresh(False)

    def up_img(self, event):
        self._move_view(0, -1)

    def down_img(self, event):
        self._move_view(0, 1)

    def right_img(self, event):
        self._move_view(1, 0)

    def left_img(self, event):
        self._move_view(-1, 0)

    def _cancel_canvas_drag(self, event=None):
        self.start_flag = 0
        capture, self._drag_capture = self._drag_capture, None
        if capture is not None:
            canvas, overlay = capture
            overlay.Reset()
            if canvas and not canvas.IsBeingDeleted():
                if canvas.HasCapture():
                    canvas.ReleaseMouse()
                canvas.Refresh(False)

    def _paint_canvas_outline(self, x, y):
        if self._drag_capture is None:
            return
        canvas, overlay = self._drag_capture
        viewport = self.scrolledWindow_img
        visible = wx.Rect(canvas.ScreenToClient(viewport.ClientToScreen((0, 0))),
                          viewport.GetClientSize()).Intersect(canvas.GetClientRect())
        if visible.IsEmpty():
            return
        scale = getattr(canvas, 'display_scale', 1)
        origin = canvas.image_origin() if isinstance(canvas, TiledImageCanvas) else wx.Point(0, 0)
        left, right = sorted((round(self.x_0 * scale), round(x * scale)))
        top, bottom = sorted((round(self.y_0 * scale), round(y * scale)))
        dc = wx.ClientDC(canvas)
        if not dc.IsOk():
            return
        layer = wx.DCOverlay(overlay, dc, visible.x, visible.y, visible.width, visible.height)
        layer.Clear()
        dc.SetPen(wx.Pen(wx.Colour(0, 255, 255), canvas.FromDIP(2)))
        dc.SetBrush(wx.TRANSPARENT_BRUSH)
        dc.DrawRectangle(left - origin.x, top - origin.y, right - left, bottom - top)

    def img_left_click(self, event):
        if self.session.replacing_input:
            return
        if not (self.indextablegui or self.aboutgui):
            # StaticBitmap is not focusable on every platform.
            self.scrolledWindow_img.SetFocus()

        self._cancel_canvas_drag()
        if not self.session.canvas_has_geometry:
            return
        x, y = event.GetPosition()
        tool = ('rotate' if self.rotation.Value else 'flip' if self.flip.Value
                else 'magnifier' if self.magnifier.Value else None)
        try:
            press = self._press_canvas(x, y, tool=tool)
        except (OSError, IndexError, ValueError) as error:
            self._present_command_error(error)
            return
        if press['drawing']:
            self.x_0, self.y_0 = x, y
            self._drag_canvas_revision = press['revision']
            self.start_flag = 1
            canvas = getattr(self, 'img_last', None)
            if canvas and canvas.IsShownOnScreen() and wx.Window.GetCapture() is None:
                canvas.CaptureMouse()
                self._drag_capture = canvas, wx.Overlay()
        elif press['edit']:
            self.show_img(submitted=True)

    def _press_canvas(self, x, y, *, tool=None, context=False):
        was_playing = self.session.playing
        try:
            result = self.session.press_canvas(x, y, select_box=self.select_img_box.Value, tool=tool, context=context)
        finally:
            self._show_canvas_pause(was_playing)
        if result is not None and result['grid'] is not None:
            self.update_status_bar_for_current_page()
        return result

    def _show_canvas_pause(self, was_playing):
        if was_playing and not self.session.playing:
            self._sync_page_presentation()

    def img_left_dclick(self, event):
        self._cancel_canvas_drag()
        self._present_box_edit(self.session.delete_canvas_boxes(
            double_click=True, select_box=self.select_img_box.Value))

    def img_left_move(self, event):
        # show mouse position
        if not hasattr(self, "show_bmp_in_panel") or self.show_bmp_in_panel is None:
            return
        if not self.session.canvas_has_geometry:
            return
        x, y = event.GetPosition()
        if self.start_flag:
            self._paint_canvas_outline(x, y)
        w, h = self.show_bmp_in_panel.size
        if not self.start_flag and not (0 <= x < w and 0 <= y < h):
            self._clear_canvas_hover(event)
            return
        px = max(0, min(x, w - 1))
        py = max(0, min(y, h - 1))
        xy_grid = self.session.canvas_origin_at(px, py)
        try:
            RGBA = self.show_bmp_in_panel.getpixel((px, py))
        except Exception:
            RGBA = (-1, -1, -1, -1)
        x = px-xy_grid[0]
        y = py-xy_grid[1]
        self.SetStatusText_([str(x)+","+str(y)+"/"+str(RGBA), "-1", "-1", "-1"])

    def _clear_canvas_hover(self, event):
        text, tip = self.session.status_fields(tr)[0]
        self.SetStatusText_([text, "-1", "-1", "-1"])
        self._status_field_tooltips[0] = tip
        event.Skip()

    def img_left_release(self, event):
        if not self.start_flag:
            return
        self._cancel_canvas_drag()
        if self.session.replacing_input:
            return
        x, y = event.GetPosition()
        was_playing = self.session.playing
        if self.session.commit_canvas_drag(
            self.x_0, self.y_0, x, y, revision=self._drag_canvas_revision,
            colour=tuple(self.colourPicker_draw.GetColour()),
        ):
            self._show_canvas_pause(was_playing)
            self.show_img(submitted=True)

    def img_wheel(self, event):
        if self.start_flag:
            return
        rotation = event.GetWheelRotation()
        if not rotation:
            return
        horizontal = event.GetWheelAxis() == wx.MOUSE_WHEEL_HORIZONTAL
        # wx reports positive rotation for right and up.
        toward_start = (rotation < 0) if horizontal else (rotation > 0)
        if event.ControlDown() or event.CmdDown():
            if self.magnifier.Value:
                self.refresh(event, zoom_direction=1 if toward_start else -1)
            return
        if horizontal or event.ShiftDown():
            self._scroll_canvas(-1 if toward_start else 1, 0)
        elif self.select_img_box.Value:
            move = self.up_img if toward_start else self.down_img
            move(event)
        else:
            viewport = self.scrolledWindow_img
            x, y = viewport.GetViewStart()
            pixels = self.session.canvas_vertical_wheel_step(self.accelerated_canvas)
            step = max(1, pixels // max(1, viewport.GetScrollPixelsPerUnit()[1]))
            dy = -step if toward_start else step
            self._scroll_canvas_to(x, max(0, y + dy))

    def _route_canvas_wheel(self, event):
        # Native wheel events can reach an ancestor of the canvas. Use the
        # event's pointer position and modifiers independently of key focus.
        receiver = event.GetEventObject()
        if not isinstance(receiver, wx.Window):
            receiver = self
        point = receiver.ClientToScreen(event.GetPosition())
        viewport = self.scrolledWindow_img
        if viewport.GetClientRect().Contains(viewport.ScreenToClient(point)):
            self.img_wheel(event)
            return
        event.Skip()

    def _toggle_canvas_tool(self, control, cursor):
        self._cancel_canvas_drag()
        if control.Value:
            for other in (self.magnifier, self.rotation, self.flip):
                if other is not control:
                    other.SetValue(False)
        self._canvas_cursor = cursor if control.Value else wx.NullCursor
        canvas = getattr(self, 'img_last', None)
        if canvas:
            canvas.SetCursor(self._canvas_cursor)

    def magnifier_fc(self, event):
        self._toggle_canvas_tool(self.magnifier, wx.Cursor(wx.CURSOR_CROSS))

    def rotation_fc(self, event):
        self._toggle_canvas_tool(self.rotation, wx.Cursor(wx.CURSOR_POINT_RIGHT))

    def flip_fc(self, event):
        image = wx.Image(get_resource_path('images/flip_cursor.png'), wx.BITMAP_TYPE_PNG)
        self._toggle_canvas_tool(self.flip, wx.Cursor(image))
