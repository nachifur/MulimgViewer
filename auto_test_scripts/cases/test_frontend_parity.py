"""Exercise the same workflows in the wx desktop and real Chromium frontends."""
from contextlib import contextmanager
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree

from PIL import Image
import test_configuration as desktop_cases
import wx

from mulimgviewer.browser import app
from mulimgviewer.browser.browser_controls import BrowserSession
from mulimgviewer.src.config_values import CONTROL_NAMES, SessionProfile, write_config
from mulimgviewer.src.languages import LANGUAGE_INFO
from support.chromium import eventually, open_browser

PACKAGE = Path(__file__).resolve().parents[2] / 'src' / 'mulimgviewer'


class FrontendParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.chromium = app._standalone_browser()
        if cls.chromium is None:
            raise unittest.SkipTest('Chromium, Chrome, or Edge is required')
        desktop_cases.ConfigurationTests.setUpClass()

    def setUp(self):
        self.desktop = desktop_cases.ConfigurationTests()
        self.desktop.setUp()
        self.addCleanup(self.desktop.doCleanups)
        self.addCleanup(self.desktop.tearDown)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.web_configs = self.root / 'web-configs'
        for directory in (self.web_configs, self.desktop.directory):
            directory.mkdir()
            for name in ('config_schema.json', 'default_config.json', 'session_config.json', 'userdef_config.json'):
                shutil.copyfile(PACKAGE / 'configs' / name, directory / name)

    def native(self):
        directory = self.desktop.directory
        return self.desktop.frame(session_profile=SessionProfile.for_application(
            directory, user_directory=self.root / 'native-profile'))

    @contextmanager
    def browser(self):
        session = BrowserSession(configuration_directory=self.web_configs,
                                 session_profile=SessionProfile.for_application(
                                     self.web_configs, user_directory=self.root / 'web-profile'))
        try:
            with patch.object(app.webbrowser, 'open'):
                server = app.start(session)
            try:
                with open_browser(self.chromium, self.root / 'chromium', 'http://' + server.address + '/') as browser:
                    eventually(lambda: browser.evaluate("typeof inputs!=='undefined' && inputs.size>0 && el('preferences_button')?.disabled===false"),
                               'Viewer did not finish initializing')
                    yield browser
            finally:
                server.shutdown()
                server.server_close()
        finally:
            session.close()

    def images(self, folder, count):
        source = self.root / folder
        source.mkdir()
        for index in range(count):
            Image.new('RGB', (24, 16), (50, index, 130)).save(source / f'{index:02}.png')
        return source

    def open_web(self, browser, source, count):
        browser.evaluate('command("open",' + json.dumps({
            'paths': [str(source)],
            'settings': {'choice_input_mode': 0, 'video_mode': False, 'row_col': '1,1'},
        }) + ')')
        eventually(lambda: browser.evaluate(f'revision>0 && Number(el("slider").max)==={count}'),
                   'The source did not appear in the browser')

    def open_index(self, browser):
        browser.evaluate('openIndex()')
        eventually(lambda: browser.evaluate('indexDialog.open && indexRows?.total>0'), 'Index did not open')

    def test_settings_menu_and_language_entry_points(self):
        layout = json.loads((PACKAGE / 'browser/ui/layouts/main_gui.json').read_text(encoding='utf-8'))
        frame = self.native()
        with self.browser() as browser:
            def leaves(node):
                if node['children']:
                    for child in node['children']:
                        yield from leaves(child)
                elif node['kind'] in ('checkbox', 'choice', 'text', 'slider', 'colour', 'button'):
                    yield node['name']

            fields = [name for pane in layout['panes'] for name in leaves(pane['content'])]
            aliases = {name: widget for widget, name in CONTROL_NAMES.items()}
            tree = ElementTree.parse(PACKAGE / 'desktop/ui/layouts/main_gui.fbp')
            menus = [node.findtext("property[@name='name']")
                     for node in tree.findall(".//object[@class='wxMenuItem']")]
            for name in fields:
                self.assertTrue(hasattr(frame, aliases.get(name, name)), name)
            for name in menus:
                self.assertIsInstance(getattr(frame, name), wx.MenuItem, name)
            self.assertEqual(browser.evaluate(json.dumps(fields + menus) + '.filter(name=>!el(name))'), [])
            self.assertEqual(browser.evaluate("Array.from(el('languageChoices').querySelectorAll('input'),node=>node.value)"),
                             list(LANGUAGE_INFO))

    def test_startup_and_reset_use_the_same_settings_and_font(self):
        frame = self.native()
        with self.browser() as browser:
            def settings_agree():
                self.assertEqual(browser.evaluate('values()'), frame._settings_values())
                self.assertEqual(browser.evaluate("el('title_font').selectedOptions[0].text"),
                                 frame.title_font.GetStringSelection())

            settings_agree()
            frame.reset_configuration(None)
            browser.evaluate("loadConfig('reset')")
            settings_agree()

    def test_browser_only_legacy_font_keeps_its_file_in_the_shared_profile(self):
        from mulimgviewer.src.render_layout import bundled_title_fonts, title_font_catalog

        user = self.root / 'legacy-browser'
        user.mkdir()
        legacy = [path for path in bundled_title_fonts() if path.suffix == '.ttf']
        write_config(user / 'web-session.json', {'output': {'title_font': 0}})
        empty_seed = self.root / 'empty-seed'
        profile = SessionProfile.for_application(empty_seed, user_directory=user)
        fonts = title_font_catalog()
        selected = profile.read()['title_font_name']
        self.assertEqual(Path(dict(fonts)[selected]), legacy[0])

    def test_legacy_configuration_roles_migrate_in_either_client(self):
        for directory in (self.web_configs, self.desktop.directory):
            (directory / 'config_schema.json').unlink()
            write_config(directory / 'default_config.json', {'output': {'show_scale': '0.33,0.33'}})
            write_config(directory / 'userdef_config.json', {'output': {'show_scale': '1,1'}})
        frame = self.native()
        with self.browser() as browser:
            for action, expected in (('reset', '1,1'), ('load', '0.33,0.33')):
                frame.load_configuration(None, config_name={'reset': 'default_config.json',
                                                            'load': 'userdef_config.json'}[action])
                browser.evaluate(f'loadConfig({json.dumps(action)})')
                self.assertEqual(browser.evaluate("el('show_scale').value"), expected)
                self.assertEqual(frame.show_scale.GetValue(), expected)

    def test_large_title_accepts_save_configuration_and_refresh(self):
        frame = self.native()
        source = self.images('title-source', 1)
        title = '\u56fe' * 2900000
        frame._open_input([str(source)], 0, video=False)
        frame.rename_edit_txt.ChangeValue(title)
        frame.save_configuration(None)
        saved = json.loads((self.desktop.directory / 'userdef_config.json').read_text(encoding='utf-8'))
        self.assertEqual(saved['output']['title_rename_text'], title)
        frame.refresh(None)
        self.assertEqual(frame.session.configuration_values()['title_rename_text'], title)
        with self.browser() as browser:
            self.open_web(browser, source, 1)
            browser.evaluate("""window.parityReplies={};
                const viewerFetch=fetch;
                fetch=(url, options)=>viewerFetch(url,options).then(response=>{
                    if(['/configuration','/command'].includes(url)&&typeof options?.body==='string'){
                        const action=JSON.parse(options.body).action;
                        if(['save','refresh'].includes(action))parityReplies[action]=response.status;
                    }
                    return response;
                });
                el('title_rename_text').value=String.fromCodePoint(0x56fe).repeat(2900000);
                el('save_config_button').click()""")
            saved_status = eventually(lambda: browser.evaluate('parityReplies.save'), 'Settings save did not return')
            self.assertEqual(saved_status, 200)
            eventually(lambda: browser.evaluate('!applyingConfiguration'), 'Save controls did not unlock')
            browser.evaluate("el('apply').click()")
            self.assertEqual(eventually(lambda: browser.evaluate('parityReplies.refresh'), 'Refresh did not return'), 200)
            saved = json.loads((self.web_configs / 'userdef_config.json').read_text(encoding='utf-8'))
            self.assertEqual(saved['output']['title_rename_text'], title)

    def test_long_title_injection_writes_the_same_png_metadata(self):
        import piexif
        import piexif.helper

        frame = self.native()
        native_source = self.images('native-title', 1)
        web_source = self.images('web-title', 1)
        title = '\u56fe' * 22500
        self.assertTrue(frame._open_input([str(native_source)], 0, video=False))

        def native_ready():
            wx.YieldIfNeeded()
            return frame.session.current_page_displayed()

        eventually(native_ready, 'Desktop image did not finish painting')
        target = (frame.session.revision, 0)
        self.assertTrue(frame.inject_new_title(title, target=target), frame.session.action_notice)
        with self.browser() as browser:
            self.open_web(browser, web_source, 1)
            browser.evaluate("""el('title_rename_text').value=String.fromCodePoint(0x56fe).repeat(22500);
                const surfaceBounds=surface.getBoundingClientRect();
                void openCanvasMenu(surfaceBounds.left+2,surfaceBounds.top+2)""")
            eventually(lambda: browser.evaluate("imageMenu.open && !el('inject').hidden"), 'Title menu did not open')
            browser.evaluate("el('inject').click()")
            browser.evaluate('controlCommands.then(()=>true)')

        def read_title(path):
            with Image.open(path) as image:
                exif = piexif.load(image.info['exif'])
                return piexif.helper.UserComment.load(exif['Exif'][piexif.ExifIFD.UserComment])

        self.assertEqual(read_title(native_source / '00.png'), title)
        self.assertEqual(read_title(web_source / '00.png'), title)

    def test_preferences_persist_the_current_settings_draft(self):
        frame = self.native()
        frame.show_scale.ChangeValue('0.77,0.77')
        with patch.object(wx.Dialog, 'ShowModal', return_value=wx.ID_OK):
            frame.show_preferences(None)
        saved_native = self.root / 'native-profile' / 'session_config.json'
        expected = json.loads(saved_native.read_text(encoding='utf-8'))['output']['show_scale']

        with self.browser() as browser:
            browser.evaluate("""const sendViewerRequest=request;
                window.failDraftOnce=true;
                window.preferenceWrites=0;
                request=(path,data)=>{
                    if(path==='/configuration'&&data.action==='draft'&&window.failDraftOnce){
                        window.failDraftOnce=false;
                        return Promise.reject(new Error('Temporary draft failure'));
                    }
                    if(path==='/preferences'&&data.hotkeys)++window.preferenceWrites;
                    return sendViewerRequest(path,data);
                };
                draftDelay=20000;
                const field=el('show_scale');
                field.value='0.77,0.77';
                field.dispatchEvent(new Event('input',{bubbles:true}));
                el('preferences_button').click();
                el('prefOK').click();void 0""")
            eventually(lambda: browser.evaluate("el('viewerMessage').open"),
                       'Failed draft did not block the preference submission')
            self.assertEqual(browser.evaluate('window.preferenceWrites'), 0)
            browser.evaluate("el('viewerMessageDismiss').click()")
            eventually(lambda: browser.evaluate("!el('prefOK').disabled"), 'Preferences did not allow retry')
            browser.evaluate("el('prefOK').click()")
            eventually(lambda: browser.evaluate("!el('preferences').open"), 'Preferences did not apply')
            self.assertEqual(browser.evaluate('window.preferenceWrites'), 1)
            saved_web = self.root / 'web-profile' / 'session_config.json'
            actual = json.loads(saved_web.read_text(encoding='utf-8'))['output']['show_scale']
            self.assertEqual(actual, expected)
            self.assertEqual(actual, '0.77,0.77')

    def test_language_switch_requires_the_current_settings_draft(self):
        with self.browser() as browser:
            browser.evaluate("""window.previousLanguage=currentLanguage;
                window.newLanguage=currentLanguage==='ja'?'es':'ja';
                window.languageWritesSent=0;
                window.blockDraft=true;
                const sendViewerRequest=request;
                request=(path,data)=>{
                    if(path==='/configuration'&&data.action==='draft'&&window.blockDraft){
                        window.blockDraft=false;
                        return Promise.reject(new Error('Draft temporarily unavailable'));
                    }
                    if(path==='/language'&&data.code)++window.languageWritesSent;
                    return sendViewerRequest(path,data);
                };
                draftDelay=20000;
                const field=el('show_scale');
                field.value='0.77,0.77';
                field.dispatchEvent(new Event('input',{bubbles:true}));
                el('languageChoices').querySelector('input[value="'+window.newLanguage+'"]').click();
                void 0""")
            eventually(lambda: browser.evaluate(
                '!window.blockDraft&&el("languageChoices").querySelector(":checked")?.value===window.previousLanguage'),
                'Language radio button did not roll back after the failed draft')
            self.assertEqual(browser.evaluate('currentLanguage'), browser.evaluate('window.previousLanguage'))
            self.assertEqual(browser.evaluate('window.languageWritesSent'), 0)

            browser.evaluate("""el('languageChoices').querySelector('input[value="'+window.newLanguage+'"]').click();
                void 0""")
            eventually(lambda: browser.evaluate('currentLanguage===window.newLanguage'),
                       'Retrying did not apply the requested language')
            self.assertEqual(browser.evaluate('window.languageWritesSent'), 1)
            saved = self.root / 'web-profile' / 'session_config.json'
            document = json.loads(saved.read_text(encoding='utf-8'))
            self.assertEqual(document['language'], browser.evaluate('window.newLanguage'))
            self.assertEqual(document['output']['show_scale'], '0.77,0.77')

    def test_temporary_frame_transfer_failure_retries_the_same_page(self):
        source = self.images('frame-retry', 2)
        with self.browser() as browser:
            self.open_web(browser, source, 2)
            browser.evaluate("""window.previousCanvas=revision;
                window.canvasFailureCommands=0;
                const fetchViewer=fetch;
                fetch=(path,options)=>{
                    if(path==='/command'&&typeof options?.body==='string'&&
                        JSON.parse(options.body).action==='display-failed')++window.canvasFailureCommands;
                    if(typeof path==='string'&&path.startsWith('/frame/')){
                        if(!window.retryFramePath){
                            window.retryFramePath=path;
                            return Promise.resolve(new Response('',{status:503}));
                        }
                        if(path===window.retryFramePath&&!window.releaseFrame){
                            return new Promise(resolve=>window.releaseFrame=()=>resolve(fetchViewer(path,options)));
                        }
                    }
                    return fetchViewer(path,options);
                };
                el('next').click();void 0""")
            eventually(lambda: browser.evaluate('Boolean(window.releaseFrame)'), 'Same frame was never retried')
            self.assertTrue(browser.evaluate('revision===window.previousCanvas'))
            self.assertEqual(browser.evaluate('window.canvasFailureCommands'), 0)
            browser.evaluate('window.releaseFrame();void 0')
            eventually(lambda: browser.evaluate('revision>window.previousCanvas'), 'Recovered frame never appeared')
            self.assertEqual(browser.evaluate('window.canvasFailureCommands'), 0)

    def test_canvas_tiles_reappear_after_scroll_without_a_second_scroll(self):
        source = self.root / 'tile-retry'
        source.mkdir()
        Image.new('RGB', (4000, 1000), (50, 15, 130)).save(source / 'canvas.png')
        with patch('mulimgviewer.src.viewer_session.tiled_display', return_value=True), self.browser() as browser:
            browser.evaluate("command('open',"+json.dumps({
                'paths': [str(source)],
                'settings': {'choice_input_mode': 0, 'video_mode': False, 'show_scale': '1,1',
                             'row_col': '1,1', 'title_show': False, 'auto_layout_check': False},
            })+')')
            eventually(lambda: browser.evaluate('tileScene?.tiles.size>0 && stage.scrollWidth>stage.clientWidth+1100'),
                       'Tiled image did not exceed the viewport')
            browser.evaluate("""const fetchViewer=fetch;
                window.previousTileCount=tileScene.tiles.size;
                fetch=(path,options)=>{
                    if(typeof path==='string'&&path.startsWith('/tile/')){
                        if(!window.failedTilePath){
                            window.failedTilePath=path;
                            return Promise.reject(new TypeError('Temporary tile transport error'));
                        }
                        if(path===window.failedTilePath&&!window.releaseTile){
                            return new Promise(resolve=>window.releaseTile=()=>resolve(fetchViewer(path,options)));
                        }
                    }
                    return fetchViewer(path,options);
                };
                stage.scrollLeft=1100;void 0""")
            eventually(lambda: browser.evaluate('Boolean(window.releaseTile)'), 'Scrolled tile was never retried')
            self.assertEqual(browser.evaluate('tileScene.tiles.size'), browser.evaluate('window.previousTileCount'))
            browser.evaluate('window.releaseTile();void 0')
            eventually(lambda: browser.evaluate("tileScene.tiles.has(window.failedTilePath.split('/').slice(-2).join(','))"),
                       'Recovered tile did not appear at the original scroll position')
            self.assertEqual(browser.evaluate('stage.scrollLeft'), 1100)

    def test_latest_sidebar_and_section_changes_survive_close(self):
        frame = self.native()
        frame._set_sidebar_preference(480)
        frame._settings_sections()['input_settings_pane'].Collapse(True)
        frame._save_session_configuration()
        native = json.loads((self.root / 'native-profile' / 'session_config.json').read_text(encoding='utf-8'))
        with self.browser() as browser:
            browser.evaluate("""const sendSettings=request;
                request=(path,data)=>path==='/configuration'&&data.action==='draft'?
                    new Promise(resolve=>window.releaseOldDraft=()=>resolve(sendSettings(path,data))):
                    sendSettings(path,data);
                saveSidebarWidth(420);void flushDraft()""")
            eventually(lambda: browser.evaluate('Boolean(window.releaseOldDraft)'), 'First draft never started')
            browser.evaluate("""saveSidebarWidth(480);
                document.querySelector('details[data-section="input_settings_pane"]').open=false;
                window.dispatchEvent(new PageTransitionEvent('pagehide'));void 0""")
            saved = self.root / 'web-profile' / 'session_config.json'

            def final_layout():
                if not saved.is_file():
                    return None
                result = json.loads(saved.read_text(encoding='utf-8'))
                if result['window_state'].get('sidebar_width_dip') == 480:
                    return result

            eventually(final_layout, 'Closing the browser lost the layout draft')
            browser.evaluate('window.releaseOldDraft();draftWrites.then(()=>true)')
            result = final_layout()
            self.assertIsNotNone(result)
            self.assertEqual(result['window_state']['sidebar_width_dip'], native['window_state']['sidebar_width_dip'])
            self.assertEqual(result['settings_sections'], native['settings_sections'])

    def test_immediate_configuration_export_captures_the_current_sidebar(self):
        frame = self.native()
        frame._set_sidebar_preference(495)
        native_file = self.root / 'native-layout.json'
        with patch('wx.FileDialog') as factory:
            dialog = factory.return_value.__enter__.return_value
            dialog.ShowModal.return_value = wx.ID_OK
            dialog.GetPath.return_value = str(native_file)
            frame.export_configuration(None)

        web_file = self.root / 'web-layout.json'
        with self.browser() as browser:
            folder = json.dumps(str(self.root))
            browser.evaluate("""const sendSettings=request;
                request=(path,data)=>path==='/configuration'&&data.action==='sidebar-width'?
                    new Promise(()=>{}):sendSettings(path,data);
                draftDelay=20000;saveSidebarWidth(495);showPicker('configuration-export',""" + folder + ')')
            eventually(lambda: browser.evaluate("el('picker').open && Boolean(listing?.path)"),
                       'Configuration export picker did not open')
            browser.evaluate("el('saveName').value='web-layout.json';el('useDir').click();void 0")
            eventually(web_file.is_file, 'Configuration export did not create the file')
            expected = json.loads(native_file.read_text(encoding='utf-8'))['window_state']['sidebar_width_dip']
            actual = json.loads(web_file.read_text(encoding='utf-8'))['window_state']['sidebar_width_dip']
            self.assertEqual(actual, expected)
            self.assertEqual(actual, 495)

    def test_power_tooltip_retains_last_sample_and_retries_after_failure(self):
        with self.browser() as browser:
            browser.evaluate("""window.tooltipReads=0;
                const viewerFetch=fetch;
                fetch=(url,options)=>{
                    if(url!=='/power-tooltip')return viewerFetch(url,options);
                    const number=++window.tooltipReads;
                    if(number===1)return Promise.resolve(new Response(JSON.stringify({sequence:1,text:'First sample'})));
                    if(number===2)return Promise.resolve(new Response('',{status:503}));
                    if(number===3)return new Promise(resolve=>window.releaseSample=()=>resolve(
                        new Response(JSON.stringify({sequence:2,text:'Recovered sample'}))));
                    return viewerFetch(url,options);
                };
                const field=el('power_mode');
                field.closest('details').open=true;
                field.scrollIntoView({block:'center'});
                field.focus();void 0""")
            eventually(lambda: browser.evaluate('Boolean(window.releaseSample)'), 'Tooltip did not retry')
            self.assertTrue(browser.evaluate("!el('powerTip').hidden&&el('powerTip').textContent==='First sample'"))
            browser.evaluate('window.releaseSample();void 0')
            eventually(lambda: browser.evaluate("!el('powerTip').hidden&&el('powerTip').textContent==='Recovered sample'"),
                       'Tooltip did not display the recovered sample')

    def test_large_unsaved_draft_is_flushed_before_browser_close(self):
        with self.browser() as browser:
            browser.evaluate("""const requestWithoutDelay=request;
                request=(path,data)=>path==='/configuration'&&data.action==='draft'?
                    new Promise((resolve,reject)=>{
                        window.releaseDraft=()=>resolve(requestWithoutDelay(path,data));
                        window.rejectDraft=()=>reject(new Error('Temporary draft failure'));
                    }):requestWithoutDelay(path,data);
                const title=el('title_rename_text');
                title.value=String.fromCodePoint(0x56fe).repeat(22500);
                title.dispatchEvent(new Event('input',{bubbles:true}));void 0""")
            try_close = """window.dispatchEvent(new Event('beforeunload',{cancelable:true}))"""
            self.assertFalse(browser.evaluate(try_close))
            eventually(lambda: browser.evaluate('Boolean(window.releaseDraft)'), 'Draft did not start saving')
            self.assertFalse(browser.evaluate(try_close))
            browser.evaluate('window.firstAttempt=window.releaseDraft;window.rejectDraft()')
            eventually(lambda: browser.evaluate('Boolean(failedDraft)'), 'Draft failure was lost')
            self.assertFalse(browser.evaluate(try_close))
            eventually(lambda: browser.evaluate('window.releaseDraft!==window.firstAttempt'), 'Draft was not retried')
            browser.evaluate('window.releaseDraft()')
            eventually(lambda: browser.evaluate('pendingDraft===null'), 'Draft did not finish saving')
            self.assertTrue(browser.evaluate(try_close))
            saved = self.root / 'web-profile' / 'session_config.json'
            self.assertEqual(json.loads(saved.read_text(encoding='utf-8'))['output']['title_rename_text'],
                             '\u56fe' * 22500)

    def test_concurrent_dialog_prompts_are_presented_in_order(self):
        with self.browser() as browser:
            browser.evaluate("""window.dialogAnswers=[];
                showViewerMessage('First message','First').then(answer=>dialogAnswers.push(answer));
                showViewerMessage('Second message','Second','Export').then(answer=>dialogAnswers.push(answer));
                void 0""")
            self.assertEqual(browser.evaluate("el('viewerMessageTitle').textContent"), 'First message')
            self.assertEqual(browser.evaluate('dialogAnswers'), [])
            browser.evaluate("el('viewerMessageDismiss').click()")
            eventually(lambda: browser.evaluate("el('viewerMessage').open && el('viewerMessageTitle').textContent==='Second message'"),
                       'Second prompt was lost')
            self.assertEqual(browser.evaluate('dialogAnswers'), [False])
            browser.evaluate("el('viewerMessageConfirm').click()")
            eventually(lambda: browser.evaluate('dialogAnswers.length===2'), 'Second prompt did not complete')
            self.assertEqual(browser.evaluate('dialogAnswers'), [False, True])

    def test_composing_escape_keeps_source_and_new_folder_editors_open(self):
        with self.browser() as browser:
            browser.evaluate("openSources(2)")
            eventually(lambda: browser.evaluate("el('sources').open"), 'Source editor did not open')
            browser.evaluate("""window.sendEscape=(id,isComposing)=>el(id).dispatchEvent(
                new KeyboardEvent('keydown',{key:'Escape',isComposing,bubbles:true,cancelable:true}));
                el('paths').value='draft path';void 0""")
            browser.evaluate("sendEscape('paths',true)")
            self.assertTrue(browser.evaluate("el('sources').open && el('paths').value==='draft path'"))
            browser.evaluate("sendEscape('paths',false)")
            self.assertFalse(browser.evaluate("el('sources').open"))
            browser.evaluate("showPicker('output',"+json.dumps(str(self.root))+")")
            eventually(lambda: browser.evaluate("el('picker').open&&!el('newFolder').disabled"),
                       'Folder picker did not finish opening')
            browser.evaluate("el('newFolder').click();el('newFolderName').value='draft folder';void 0")
            browser.evaluate("sendEscape('newFolderName',true)")
            self.assertTrue(browser.evaluate("!el('newFolderForm').hidden&&el('newFolderName').value==='draft folder'"))
            browser.evaluate("sendEscape('newFolderName',false)")
            self.assertTrue(browser.evaluate("el('newFolderForm').hidden&&el('picker').open"))

    def test_rapid_next_match_activations_are_both_applied(self):
        frame = self.native()
        source = self.images('search-source', 8)
        frame._open_input([str(source)], 0, video=False)
        frame.index_table_gui(None)
        native = frame.indextablegui
        native.m_search_txt.SetValue('.png')
        native.search_txt(None)
        def native_matches():
            wx.YieldIfNeeded()
            return len(native.id_list) > 2
        eventually(native_matches, 'Desktop search did not return')
        native.next_txt(None)
        native.next_txt(None)
        with self.browser() as browser:
            self.open_web(browser, source, 8)
            self.open_index(browser)
            browser.evaluate("el('indexSearch').value='.png';el('indexFind').click()")
            eventually(lambda: browser.evaluate('indexMatches.length>2 && activeIndexSearch===null'),
                       'Browser search did not return')
            browser.evaluate("""const viewerIndexFetch=indexFetch;
                indexFetch=data=>data.validate_context?
                    new Promise(resolve=>window.releaseValidation=()=>resolve(viewerIndexFetch(data))):
                    viewerIndexFetch(data);
                el('nextMatch').click();el('nextMatch').click();window.releaseValidation();void 0""")
            eventually(lambda: browser.evaluate('!indexRows.pendingMatch'), 'Match validation did not finish')
            self.assertEqual(browser.evaluate('matchPosition'), native.id)
            self.assertEqual(native.id, 2)

    def test_stale_workbook_does_not_prompt_for_overwrite(self):
        frame = self.native()
        source = self.images('first-source', 8)
        replacement = self.images('replacement', 1)
        existing = self.root / 'existing.xlsx'
        existing.write_bytes(b'existing workbook')
        frame._open_input([str(source)], 0, video=False)
        frame.index_table_gui(None)
        index = frame.indextablegui
        frame._open_input([str(replacement)], 0, video=False)
        def late_collision(*args, **kwargs):
            raise FileExistsError(existing)
        with patch('mulimgviewer.desktop.ui.dialogs.index_table.confirm_file_replacement') as confirmation:
            index._begin_export(late_collision, existing, overwrite=False)
            def desktop_export_completed():
                wx.YieldIfNeeded()
                return index.export_button.IsEnabled()
            eventually(desktop_export_completed, 'Desktop did not finish the export')
            confirmation.assert_not_called()

        with self.browser() as browser:
            self.open_web(browser, source, 8)
            self.open_index(browser)
            payload = json.dumps({'directory': str(self.root), 'name': existing.name})
            browser.evaluate("""const viewerIndexFetch=indexFetch;
                indexFetch=data=>data.save_workbook&&!data.overwrite?
                    new Promise(resolve=>window.releaseExport=()=>resolve(new Response(
                        JSON.stringify({exists:true,path:data.name})))):viewerIndexFetch(data);
                void submitIndexWorkbook({...""" + payload + ', view:indexRows.view, context:indexContext})')
            eventually(lambda: browser.evaluate('Boolean(window.releaseExport)'), 'Export was not started')
            self.open_web(browser, replacement, 1)
            browser.evaluate('window.releaseExport()')
            eventually(lambda: browser.evaluate("el('viewerMessage').open || !indexExportBusy"),
                       'Browser did not finish the export')
            self.assertFalse(browser.evaluate("el('viewerMessage').open"))
            self.assertTrue(browser.evaluate("el('indexStatus').textContent.startsWith('Export failed:')"))
            self.assertEqual(existing.read_bytes(), b'existing workbook')
