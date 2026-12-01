"""Native index window and event handling."""
import threading
import weakref
import wx
from concurrent.futures import CancelledError, ThreadPoolExecutor
from pathlib import Path
from .index_table_gui import IndexTableGui
from .configuration import confirm_file_replacement
from .localization import bind_window, tr
from ..src.index_model import (
    INDEX_CACHE_PROBE_INTERVAL_MS,
    INDEX_CACHE_PROBE_LIMIT,
    INDEX_COPY_ERROR,
    index_cache_present,
    index_export_path,
    export_filename,
    index_display_cells,
    index_display_entry,
    view_columns,
    write_index_xlsx,
)



class IndexTable(IndexTableGui):
    def __init__(self, parent, catalog, out_path_str='', on_jump=None, refresh=None, auto_export=False, show=True, on_locate=None, on_jump_item=None,
                 validate_context=None, export_workbook=None, export_dataset=None, search_index=None, on_jump_row=None):
        super().__init__(parent)
        self.catalog = catalog
        self._output_directory = out_path_str if callable(out_path_str) else lambda: out_path_str
        self.on_jump, self.refresh_model = on_jump, refresh
        self.on_locate, self.on_jump_item, self.on_jump_row = on_locate, on_jump_item, on_jump_row
        self.validate_context = validate_context
        self.export_workbook = export_workbook
        self.search_index = search_index
        self.locate_main_button.Enable(on_locate is not None)
        self._closed = False
        self._revision = 0
        self._cache_states = {}
        self._probe_future = None
        self._selected_entry = None
        self.m_search_txt.SetDescriptiveText('Name, path, page:12 or id:25')
        self._stop = threading.Event()
        self._search_cancel = threading.Event()
        self._workers = ThreadPoolExecutor(2, thread_name_prefix='index-table')
        self.id_list, self.id = [], 0
        self.Bind(wx.EVT_WINDOW_DESTROY, self._on_destroy)
        self.m_search_txt.Bind(wx.EVT_TEXT, self._search_text_changed)
        self.change_view(None)
        self.resize_controls_row(None)
        self.Layout()
        self._probe_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER,self._probe_visible,self._probe_timer)
        self._probe_timer.Start(INDEX_CACHE_PROBE_INTERVAL_MS)
        bind_window(self)
        self.Show(show)
        output_directory = self._output_directory()
        if auto_export and output_directory:
            if export_dataset is None:
                self._export(Path(output_directory) / export_filename(0, catalog.video), view=0)
            else:
                self._begin_export(export_dataset, catalog.context, cancel=self._stop.is_set)

    def _catalog_is_current(self):
        if self.validate_context is not None:
            try:
                self.validate_context(self.catalog.context)
            except ValueError as error:
                message = tr(str(error))
                if self.match_label.GetLabel() != message:
                    self.match_label.SetLabel(message)
                return False
        return True

    def change_view(self, event):
        if event is not None and not self._catalog_is_current():
            self._choose_view(self.view)
            return
        self._search_cancel.set()
        self._revision += 1
        self.id_list, self.id = [], 0
        caption = self.view_choice.GetStringSelection()
        self.view = next((i for i, name in enumerate(('Sources', 'Pages', 'Visual items'))
                          if caption in (name, tr(name))), 0)
        self.index_table.SetItemCount(0)
        self.index_table.DeleteAllColumns()
        for number,column in enumerate(view_columns(self.view,self.catalog.video)):
            self.index_table.InsertColumn(number,tr(column.label),width=column.width)
        self.index_table.get_row = self._display_row
        self.index_table.SetItemCount(self.catalog.rows(self.view))
        self.index_table.Refresh()
        self._selected_entry = None
        self._selected_index = None
        self._refresh_language()
        self.path_details.ChangeValue('')
        self.copy_frame_button.Disable(); self.copy_source_button.Disable(); self.jump_button.Disable()
        self._update_buttons()

    def _refresh_language(self):
        self.m_search_txt.SetDescriptiveText(tr('Name, path, page:12 or id:25'))
        for n, column in enumerate(view_columns(self.view, self.catalog.video)):
            item = self.index_table.GetColumn(n)
            item.SetText(tr(column.label))
            self.index_table.SetColumn(n, item)
        summary = self.catalog.summary_fields()
        summary.update(mode=tr(summary['mode']), input=tr(summary['input']))
        self.summary.SetLabel(tr('{mode} | {input} | {pages} pages | {sources} source entries | {items} visual items').format(**summary))
        if self.id_list:
            self._show_match_status()
        else:
            self.match_label.SetLabel(tr('Double-click a row to go to its page; counters start at 1'))
        if getattr(self, '_selected_index', None) is not None:
            self._select_index(self._selected_index, preserve_details=True)

    def _update_buttons(self):
        self.b_last_txt.Enable(bool(self.id_list) and self.id > 0)
        self.b_next_txt.Enable(bool(self.id_list) and self.id < len(self.id_list)-1)

    def search_txt(self, event):
        if not self._catalog_is_current():
            return
        query = self.m_search_txt.GetValue().strip()
        if not query:
            self.clear_search(None)
            return
        self._invalidate_search()
        revision = self._revision
        self._search_cancel = cancel = threading.Event()
        model, view, stop = self.catalog, self.view, self._stop
        search = self.search_index

        def cancelled():
            return stop.is_set() or cancel.is_set()

        def run():
            if search is not None:
                return search(query, view, getattr(model, 'context', None), cancel=cancelled)
            target = model.search_view(query, view)
            matches, limited = model.search(query, target, cancelled)
            return dict(view=target, matches=matches, limited=limited)

        self.match_label.SetLabel(tr('Searching...'))
        ref = weakref.ref(self)
        future = self._workers.submit(run)

        def done(completed):
            try:
                result, error = completed.result(), None
            except CancelledError:
                return
            except Exception as failure:
                result, error = None, str(failure)

            def deliver():
                owner = ref()
                if owner is None or owner._closed or owner._revision != revision or not owner._catalog_is_current():
                    return
                if error is not None:
                    owner.match_label.SetLabel(tr(error))
                    return
                target = result['view']
                if target != owner.view:
                    owner._choose_view(target)
                    owner.change_view(None)
                owner.id_list, owner.id = result['matches'], 0
                owner._matches_limited = result['limited']
                if not owner.id_list:
                    owner.match_label.SetLabel(tr('No matches'))
                owner.set_pos(0)

            wx.CallAfter(deliver)

        future.add_done_callback(done)

    def _invalidate_search(self):
        self._search_cancel.set()
        self._revision += 1
        self.id_list, self.id = [], 0
        self._update_buttons()

    def _search_text_changed(self, event):
        self._invalidate_search()
        self.match_label.SetLabel(tr('Search cleared') if not self.m_search_txt.GetValue().strip() else '')
        event.Skip()

    def clear_search(self, event):
        self._invalidate_search()
        self.m_search_txt.ChangeValue('')
        self.match_label.SetLabel(tr('Search cleared'))

    def _show_match_status(self):
        self.match_label.SetLabel(tr('Match {current}/{total}').format(current=self.id+1,total=len(self.id_list))
                                 + (tr(' (first 10000)') if getattr(self, '_matches_limited', False) else ''))

    def set_pos(self, index):
        if not self._catalog_is_current():
            return
        if self.id_list:
            self.id = max(0,min(index,len(self.id_list)-1))
            row = self.id_list[self.id]
            self.index_table.Select(row)
            self.index_table.Focus(row)
            self.index_table.EnsureVisible(row)
            self._show_match_status()
        self._update_buttons()

    def next_txt(self, event):
        self.set_pos(self.id+1)

    def last_txt(self, event):
        self.set_pos(self.id-1)

    def activate_row(self, event):
        self._jump_row(event.GetIndex())

    def refresh_index(self, event):
        self._cache_states.clear()
        if self.refresh_model:
            self.catalog = self.refresh_model()
        self.change_view(None)

    def export_index(self, event):
        if not self._catalog_is_current():
            return
        title = tr('Export index')
        with wx.FileDialog(self, title, defaultDir=self._output_directory(),
                           defaultFile=export_filename(self.view,self.catalog.video), wildcard='Excel workbook (*.xlsx)|*.xlsx',
                           style=wx.FD_SAVE) as dialog:
            while dialog.ShowModal() == wx.ID_OK:
                chosen = Path(dialog.GetPath())
                try:
                    path = index_export_path(chosen.parent, chosen.name)
                    overwrite = path.exists()
                except (OSError, ValueError) as error:
                    wx.MessageBox(tr(str(error)), title, wx.OK | wx.ICON_ERROR, self)
                    continue
                if overwrite and not confirm_file_replacement(self, path):
                    continue
                self._export(path, overwrite=overwrite)
                return

    def _export(self, path, view=None, *, overwrite=True):
        if not self._catalog_is_current():
            return
        view = self.view if view is None else view
        if self.export_workbook is None:
            self._begin_export(write_index_xlsx, path, self.catalog, view, self._stop.is_set,
                               reported_path=path, overwrite=overwrite)
        else:
            self._begin_export(self.export_workbook, path, view, self.catalog.context,
                               cancel=self._stop.is_set, overwrite=overwrite)

    def _begin_export(self, operation, *args, reported_path=None, **options):
        self.export_button.Disable()
        self.match_label.SetLabel(tr('Exporting index...'))
        future = self._workers.submit(operation, *args, **options)
        ref = weakref.ref(self)
        def done(completed):
            conflict = False
            try:
                result = completed.result()
                path = reported_path if reported_path is not None else result
                message = tr('Exported: {path}').format(path=path) if path else ''
            except Exception as error:
                conflict = isinstance(error, FileExistsError) and options.get('overwrite') is False
                message = '' if conflict else tr('Export failed: {error}').format(error=tr(str(error)))
            def deliver():
                owner = ref()
                if owner is not None and not owner._closed:
                    owner.export_button.Enable()
                    owner.match_label.SetLabel(message)
                    if conflict and owner._catalog_is_current() and confirm_file_replacement(owner, args[0]):
                        owner._begin_export(operation, *args, reported_path=reported_path,
                                            **{**options, 'overwrite': True})
            wx.CallAfter(deliver)
        future.add_done_callback(done)

    def _on_destroy(self, event):
        if event.GetEventObject() is self:
            self._shutdown()
        event.Skip()

    def _shutdown(self):
        self._closed = True
        if hasattr(self,'_probe_timer'):self._probe_timer.Stop()
        self._stop.set()
        self._search_cancel.set()
        self._workers.shutdown(wait=False,cancel_futures=True)

    def close(self, event):
        self._shutdown()
        self.Destroy()

    def _display_row(self, index):
        state = self._cache_states.get(self.catalog.row(2, index)[6]) if self.view == 2 else None
        cells = index_display_cells(self.catalog, self.view, index, state, translate=tr)
        return tuple(map(str, cells))

    def _probe_visible(self, event):
        if self._closed or self.view!=2 or (self._probe_future and not self._probe_future.done()):return
        if not self._catalog_is_current():
            return
        first=max(0,self.index_table.GetTopItem())
        last=min(self.catalog.visual_total,first+min(INDEX_CACHE_PROBE_LIMIT,max(1,self.index_table.GetCountPerPage()+1)))
        if last<=first:return
        paths=[self.catalog.row(2,row)[6] for row in range(first,last)]
        if self._selected_entry:paths.append(self._selected_entry['path'])
        revision = self._revision
        future=self._workers.submit(lambda:{path:index_cache_present(path) for path in paths})
        self._probe_future=future; ref=weakref.ref(self)
        def done(completed):
            if completed.cancelled():return
            try:states=completed.result()
            except OSError:states={}
            def deliver():
                owner=ref()
                if owner is None or owner._closed or owner._revision != revision:return
                if all(owner._cache_states.get(path) == present for path, present in states.items()):
                    return
                owner._cache_states.update(states)
                while len(owner._cache_states)>512:owner._cache_states.pop(next(iter(owner._cache_states)))
                owner.index_table.Refresh()
                selected=owner.index_table.GetFirstSelected()
                if selected<0:selected=getattr(owner,'_selected_index',None)
                if selected is not None and selected>=0:owner._select_index(selected,preserve_details=True)
            wx.CallAfter(deliver)
        future.add_done_callback(done)

    def select_row(self, event):
        self._select_index(event.GetIndex())

    def _select_index(self, index, preserve_details=False):
        self._selected_index=index
        state = self._cache_states.get(self.catalog.row(2, index)[6]) if self.view == 2 else None
        entry = index_display_entry(self.catalog, self.view, index, state, translate=tr, include_cells=False)
        self._selected_entry = entry
        text = entry['details']
        details=self.path_details
        selection=details.GetSelection()
        reading=preserve_details and (details.HasFocus() or selection[0]!=selection[1])
        if details.GetValue()!=text and not reading:
            position=details.GetInsertionPoint()
            scroll=details.GetScrollPos(wx.VERTICAL)
            details.ChangeValue(text)
            if preserve_details:
                details.SetInsertionPoint(min(position,details.GetLastPosition()))
                details.ScrollLines(scroll-details.GetScrollPos(wx.VERTICAL))
        self.copy_frame_button.Enable(bool(entry['path']))
        self.copy_source_button.Enable(bool(entry['source']))
        self.jump_button.Enable(True)

    def _copy_path(self, value):
        if not value:
            return
        if wx.TheClipboard.Open():
            try:
                if wx.TheClipboard.SetData(wx.TextDataObject(value)):
                    return
            finally:
                wx.TheClipboard.Close()
        self.match_label.SetLabel(tr(INDEX_COPY_ERROR))

    def copy_frame_path(self,event):
        if self._selected_entry:self._copy_path(self._selected_entry['path'])

    def copy_source_path(self,event):
        if self._selected_entry:self._copy_path(self._selected_entry['source'])

    def jump_selected(self,event):
        if self._selected_index is not None:
            self._jump_row(self._selected_index)

    def _jump_row(self, index):
        if not self._catalog_is_current():
            return
        context = getattr(self.catalog, 'context', None)
        accepted = None
        if self.on_jump_row:
            accepted = self.on_jump_row(self.view, index, context)
        elif self.on_jump_item or self.on_jump:
            page, rank = self.catalog.jump_location(self.view, index)
            if self.on_jump_item:
                accepted = self.on_jump_item(page, rank, context)
            else:
                self.on_jump(page)
        if accepted is False:
            self.match_label.SetLabel(tr('Main layout/input changed. Refresh the index before jumping.'))

    def locate_main_image(self,event):
        if not self.on_locate:
            return
        # Refresh a potentially stale snapshot, then use the displayed main page.
        self.refresh_index(None)
        location = self.on_locate(self.catalog)
        if location is None:
            self.match_label.SetLabel(tr('No displayed image to locate'))
            return
        page, index = location['page'], location['row']
        self._choose_view(2)
        self.change_view(None)
        self.index_table.Select(index)
        self.index_table.Focus(index)
        self.index_table.EnsureVisible(index)
        self._select_index(index)
        self.match_label.SetLabel(tr('Located Visual ID {item} on page {page}').format(item=index+1,page=page+1))

    def _choose_view(self, view):
        """Resolve semantic view IDs independently of the FBP choice order."""
        caption = ('Sources', 'Pages', 'Visual items')[view]
        index = self.view_choice.FindString(tr(caption))
        if index != wx.NOT_FOUND:
            self.view_choice.SetSelection(index)

    def resize_controls_row(self, event):
        """Preserve FBP sizes, increasing minima only to fit native font/DPI."""
        # FlexGridSizer updates rows sequentially. Do not recalculate its
        # minima inside a child SIZE event while the parent is still laying out.
        if event is not None:
            event.Skip()
            if not getattr(self, '_controls_resize_pending', False):
                self._controls_resize_pending = True
                wx.CallAfter(self.resize_controls_row, None)
            return
        self._controls_resize_pending = False
        if getattr(self, '_closed', False) or not self:
            return
        panel = self.m_search_txt.GetParent()
        if panel.GetSizer() is not None:
            if not hasattr(panel, '_fbp_min_height'):
                panel._fbp_min_height = panel.GetMinSize().height
            row = panel.GetSizer().GetMinSize()
            needs_scroll = isinstance(panel,wx.ScrolledWindow) and row.width > panel.GetClientSize().width
            scrollbar = max(0, wx.SystemSettings.GetMetric(wx.SYS_HSCROLL_Y, panel)) if needs_scroll else 0
            # Native control metrics can change after the first layout (font,
            # DPI, wx version). WrapSizer's cached minimum can then be too low.
            content=max([row.height]+[item.GetWindow().GetRect().GetBottom()+item.GetBorder()+1
                for item in panel.GetSizer().GetChildren() if item.GetWindow() and item.IsShown()])
            required = max(panel._fbp_min_height, content + scrollbar)
            if panel.GetMinSize().height != required:
                panel.SetMinSize((panel.GetMinSize().width, required))
                self.Layout()
            if isinstance(panel,wx.ScrolledWindow):panel.FitInside()
        root = self.GetSizer()
        if root is not None:
            if not hasattr(self, '_fbp_index_min_height'):
                self._fbp_index_min_height = self.GetMinSize().height
            decoration = self.GetSize().height - self.GetClientSize().height
            minimum = max(self._fbp_index_min_height, root.GetMinSize().height + decoration)
            if self.GetMinSize().height != minimum:
                self.SetMinSize((self.GetMinSize().width, minimum))
                if self.GetSize().height < minimum:
                    self.SetSize((self.GetSize().width, minimum))
        if event is not None:
            event.Skip()
