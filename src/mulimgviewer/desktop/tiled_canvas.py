"""Native viewport for displaying a large Pillow canvas."""
from collections import OrderedDict
import math
import traceback
import wx
from ..src.canvas import DISPLAY_TILE_SIZE, display_tile

# wx tiled display
class TiledImageCanvas(wx.Panel):
    tile_size=DISPLAY_TILE_SIZE
    cache_limit=8*1024**2

    def __init__(self,parent,viewport,image,scale=1.0):
        super().__init__(parent)
        self.viewport=viewport
        self.tiles=OrderedDict()
        self.tile_bytes=0
        self.SetBackgroundStyle(wx.BG_STYLE_PAINT)
        self.Bind(wx.EVT_PAINT,self._paint)
        self.display_scale=scale
        self.viewport_backed=round(max(image.size)*scale)>32767
        self.SetImage(image)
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
        # Programmatic Scroll() (keyboard/panning) does not emit EVT_SCROLLWIN.
        if self.GetPosition()!=(0,0):wx.CallAfter(self._sync_viewport)
        event.Skip()

    def _sync_viewport(self):
        if not self or not self.viewport:return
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
            handler(event)
        self.Bind(event_type,logical_event)

    def SetImage(self,image):
        # Pixels belong to the immutable displayed frame. No full wx bitmap
        # or second RGBA byte buffer is needed for this backend.
        self.image=image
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

    def _paint(self,event):
        origin=self.image_origin()
        update=self.GetUpdateRegion().GetBox()
        update.Offset(origin)
        visible=self.visible_rect().Intersect(update)
        # BeginPaint validates the native update region on Windows. Capture
        # it before constructing PaintDC, otherwise repaint can look empty.
        dc=wx.PaintDC(self)
        if visible.IsEmpty():return
        try:
            local=wx.Rect(visible)
            local.Offset(-origin.x,-origin.y)
            with wx.DCClipper(dc,local):
                dc.SetBackground(wx.Brush(self.GetBackgroundColour()))
                dc.Clear()
                step=self.tile_size
                scale=self.display_scale
                dc.SetDeviceOrigin(-origin.x,-origin.y)
                dc.SetUserScale(scale,scale)
                for y in range(int(visible.y/scale)//step*step,min(self.image.height, math.ceil((visible.y+visible.height)/scale)),step):
                    for x in range(int(visible.x/scale)//step*step,min(self.image.width, math.ceil((visible.x+visible.width)/scale)),step):
                        dc.DrawBitmap(self._tile(x,y),x,y,True)
        except (RuntimeError,MemoryError) as error:
            # Do not let an OS graphics allocation error escape an EVT_PAINT
            # callback or trigger a perpetual refresh/redecode loop.
            dc.DrawText(f'Display unavailable: {error}',visible.x-origin.x,visible.y-origin.y)
