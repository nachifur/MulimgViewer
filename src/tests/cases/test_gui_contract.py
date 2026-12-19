"""FBP names/events and persisted choice indices must match generated GUI code."""
import ast
from pathlib import Path
import unittest
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[3]
PACKAGE = ROOT / 'src/mulimgviewer'
GUI = PACKAGE / 'desktop/ui/layouts'
CONTROLS={'wxCollapsiblePane','wxButton','wxTextCtrl','wxChoice','wxSlider','wxCheckBox','wxColourPickerCtrl',
    'wxListCtrl','wxSplitterWindow','wxPanel','wxScrolledWindow','wxStaticText','wxToggleButton',
    'wxSpinCtrl','wxSearchCtrl','wxStatusBar','wxRichTextCtrl','wxHyperlinkCtrl'}


def project(name):
    return GUI/(name+'.fbp')


class GuiContractTests(unittest.TestCase):
    def test_backend_has_no_frontend_imports(self):
        core = PACKAGE / 'src'
        for path in core.rglob('*.py'):
            tree = ast.parse(path.read_text(encoding='utf-8-sig'))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    names = [node.module] if node.module else [a.name for a in node.names]
                elif isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                else:
                    continue
                for name in names:
                    self.assertTrue({'wx', 'desktop', 'browser'}.isdisjoint(name.split('.')),
                                    f'{path.relative_to(core)}:{node.lineno} imports {name}')

    def test_frontend_adapters_access_session_instead_of_model_internals(self):
        internals = {'backend', 'cfg', 'manager', 'video_pipeline', 'image_pipeline',
                     'export_control', 'save_pool', 'processing', 'closed', 'exif', 'options', 'frame'}
        for directory in (PACKAGE / 'desktop', PACKAGE / 'browser'):
            for path in directory.rglob('*.py'):
                tree = ast.parse(path.read_text(encoding='utf-8-sig'))
                for node in ast.walk(tree):
                    if not isinstance(node, ast.Attribute) or node.attr not in internals:
                        continue
                    receiver = node.value
                    direct_session = (
                        isinstance(receiver, ast.Name) and receiver.id == 'session'
                        or isinstance(receiver, ast.Attribute) and receiver.attr == 'session'
                    )
                    browser_subclass = (
                        path.name == 'browser_controls.py'
                        and isinstance(receiver, ast.Name) and receiver.id == 'self'
                    )
                    self.assertFalse(direct_session or browser_subclass,
                                     f'{path.name}:{node.lineno} accesses {node.attr}')

    def test_browser_form_matches_fbp_generation(self):
        import subprocess
        import sys

        root = ROOT
        result = subprocess.run(
            [sys.executable, 'src/tools/generate_gui.py', '--browser-only', '--check'],
            cwd=root, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_main_gui_uses_descriptive_control_and_sizer_names(self):
        import re
        for obj in ET.parse(project('main_gui')).findall('.//object'):
            name=obj.findtext("property[@name='name']",'')
            self.assertFalse(re.match(r'^(m_|(?:fg|b|g|w|sb)Sizer\d)',name),name)

    def test_panels_do_not_have_control_only_validator_properties(self):
        for name in ('main_gui','index_table_gui','about_gui','source_selection_gui'):
            for panel in ET.parse(project(name)).findall(".//object[@class='wxPanel']"):
                unsupported=[p.get('name') for p in panel.findall('property')
                             if p.get('name','').startswith('validator_')]
                self.assertEqual(unsupported,[],f'{name}: wxPanel has unsupported validators')

    def test_gui_imports_from_source_checkout_and_installed_package(self):
        import subprocess
        import sys
        root=ROOT
        for base,package in ((root,'src.mulimgviewer'),(root/'src','mulimgviewer')):
            with self.subTest(package=package):
                code=(f'import sys; sys.path.insert(0,{str(base)!r}); '
                      f'from {package}.desktop.ui.layouts.main_gui import MulimgViewerGui; '
                      f'from {package}.desktop.ui.settings_panel import SettingsSection')
                result=subprocess.run([sys.executable,'-I','-c',code],cwd=root,
                                      capture_output=True,text=True,timeout=30)
                self.assertEqual(result.returncode,0,result.stderr)

    def test_fbp_control_names_are_present_in_generated_modules(self):
        for name in ('main_gui','index_table_gui','about_gui','source_selection_gui'):
            fbp=ET.parse(project(name))
            tree=ast.parse((GUI/(name+'.py')).read_text(encoding='utf-8-sig'))
            actual={node.attr for node in ast.walk(tree) if isinstance(node,ast.Attribute)
                and isinstance(node.value,ast.Name) and node.value.id=='self' and isinstance(node.ctx,ast.Store)}
            for obj in fbp.findall('.//object'):
                prop=obj.find("property[@name='name']")
                if obj.get('class') in CONTROLS and prop is not None:
                    with self.subTest(gui=name,control=prop.text):self.assertIn(prop.text,actual,'Regenerate GUI from FBP')

    def test_fbp_event_handlers_exist_in_generated_modules(self):
        for name in ('main_gui','index_table_gui','about_gui','source_selection_gui'):
            fbp=ET.parse(project(name))
            tree=ast.parse((GUI/(name+'.py')).read_text(encoding='utf-8-sig'))
            methods={node.name for node in ast.walk(tree) if isinstance(node,ast.FunctionDef)}
            for event in fbp.findall('.//event'):
                if event.text and event.text.strip():
                    with self.subTest(gui=name,event=event.get('name'),handler=event.text.strip()):
                        self.assertIn(event.text.strip(),methods,'Regenerate GUI from FBP')

    def test_format_power_and_input_choices_keep_fbp_order_and_defaults(self):
        import re
        expected={}
        for obj in ET.parse(project('main_gui')).findall('.//object'):
            name=obj.find("property[@name='name']")
            if name is not None and name.text in ('save_format','cache_save_format','power_mode','choice_input_mode'):
                expected[name.text]=(re.findall(r'"([^"]*)"',obj.find("property[@name='choices']").text),
                    int(obj.find("property[@name='selection']").text))
        tree=ast.parse((GUI/'main_gui.py').read_text(encoding='utf-8-sig'))
        choices={};selections={}
        constants={target.id:ast.literal_eval(node.value) for node in ast.walk(tree)
            if isinstance(node,ast.Assign) and isinstance(node.value,(ast.List,ast.Tuple))
            for target in node.targets if isinstance(target,ast.Name)}
        for node in ast.walk(tree):
            if isinstance(node,ast.Assign) and isinstance(node.value,ast.Call):
                for target in node.targets:
                    if isinstance(target,ast.Attribute) and target.attr in expected:
                        values=next((kw.value for kw in node.value.keywords if kw.arg=='choices'),None)
                        if values is None and len(node.value.args)>4:values=node.value.args[4]
                        if values is not None:choices[target.attr]=constants[values.id] if isinstance(values,ast.Name) else ast.literal_eval(values)
            if isinstance(node,ast.Call) and isinstance(node.func,ast.Attribute) and node.func.attr=='SetSelection':
                owner=node.func.value
                if isinstance(owner,ast.Attribute) and owner.attr in expected:selections[owner.attr]=ast.literal_eval(node.args[0])
        self.assertEqual({key:(choices[key],selections[key]) for key in expected},expected)
        self.assertEqual(expected['save_format'],(['jpg','png','pdf'],0))
        self.assertEqual(expected['cache_save_format'][0],['JPG (lossy)','PNG (lossless)','Auto'])


if __name__=='__main__':unittest.main()
