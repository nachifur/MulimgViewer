"""Generate desktop GUI modules and the browser form metadata from FBP."""
import argparse
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / 'src/mulimgviewer'
DESKTOP_LAYOUTS = PACKAGE / 'desktop/ui/layouts'
FORM = PACKAGE / 'browser/ui/layouts/main_gui.json'
LIMITS = PACKAGE / 'configs/setting_limits.json'
FORM_KINDS = {
    'wxChoice': 'choice', 'wxSlider': 'slider', 'wxCheckBox': 'checkbox',
    'wxColourPickerCtrl': 'colour', 'wxStaticText': 'label',
    'wxButton': 'button', 'wxTextCtrl': 'text',
}
FIELD_LABELS = {
    'row_col': 'Page', 'row_col_one_img': 'Per source', 'row_col_img_unit': 'Image unit',
    'show_all_func_layout': 'Algorithms', 'magnifer_row_col': 'Magnifiers',
    'show_scale': 'Display scale', 'img_resolution': 'Image size', 'image_interp': 'Zoom interpolation',
    'choice_normalized_size': 'Size mode', 'customfunc_choice': 'Algorithm',
    'choice_output': 'Output mode', 'choice_input_mode': 'Input mode', 'gap': 'Gaps (X,Y for each level)',
}


def browser_form():
    from src.mulimgviewer.src.config_values import CONTROL_NAMES

    settings = json.loads((PACKAGE / 'configs/default_config.json').read_text(encoding='utf-8'))['output']
    sections = {}
    fields, panes, menus = [], [], []
    limits = {}

    def properties(node):
        return {prop.get('name'): prop.text or '' for prop in node.findall('property')}

    def describe(node):
        children = [describe(child) for child in node.findall('object')]
        widget = node.get('class')
        if widget == 'sizeritem':
            return children[0]
        props = properties(node)
        name = props.get('name', '')
        shape = dict(kind=FORM_KINDS.get(widget, 'group'), name=CONTROL_NAMES.get(name, name),
                     label=props.get('label', '').replace('&&', '&'), children=children)
        if (widget in ('wxButton', 'wxStaticText') or
                (widget == 'wxTextCtrl' and shape['name'] not in settings)) and props.get('tooltip'):
            shape['hint'] = props['tooltip']
        if props.get('cols'):
            shape['columns'] = int(props['cols'])
        if props.get('orient') == 'wxHORIZONTAL':
            shape['horizontal'] = True
        for prop, key in (('minValue', 'minimum'), ('maxValue', 'maximum'), ('shortcut', 'shortcut')):
            if props.get(prop):
                shape[key] = props[prop]
        return shape

    def collect_fields(node, group='Input'):
        props = properties(node)
        group = sections.get(props.get('name'), group)
        name = props.get('name', '')
        key = CONTROL_NAMES.get(name, name)
        if key in settings:
            choices = re.findall(r'"([^"]*)"', props.get('choices', ''))
            if choices and key != 'customfunc_choice':
                start = int(key == 'power_mode')
                limits[key] = [start, start + len(choices) - 1]
            elif node.get('class') == 'wxSlider':
                limits[key] = [int(props['minValue']), int(props['maxValue'])]
            fields.append(dict(name=key, group=group,
                               label=props.get('label') or FIELD_LABELS.get(key, key.replace('_', ' ').capitalize()),
                               choices=choices,
                               hint=props.get('tooltip', '')))
        for child in node.findall('object'):
            collect_fields(child, group)

    main = ET.parse(DESKTOP_LAYOUTS / 'main_gui.fbp')
    for node in main.iter('object'):
        name = node.findtext("property[@name='name']", '')
        if name.endswith('_settings_pane'):
            header, content = describe(node)['children'][0]['children']
            sections[name] = header['label']
            panes.append(dict(name=name, title=header['label'], content=content))
        elif node.get('class') == 'wxMenu':
            menus.append(describe(node))
    collect_fields(main.getroot())
    links = [dict(label=node.findtext("property[@name='label']"), url=node.findtext("property[@name='url']"))
             for node in ET.parse(DESKTOP_LAYOUTS / 'about_gui.fbp').iter('object') if node.get('class') == 'wxHyperlinkCtrl']
    return dict(panes=panes, menus=menus, links=links, fields=fields), limits


def write_browser_form(check):
    import sys
    # The script also runs directly as python src/tools/generate_gui.py.
    sys.path.insert(0, str(ROOT))
    form, limits = browser_form()
    for path, data in ((FORM, form), (LIMITS, limits)):
        expected = json.dumps(data, ensure_ascii=False, indent=2) + '\n'
        if check:
            if not path.is_file() or path.read_text(encoding='utf-8') != expected:
                relative = path.relative_to(PACKAGE).as_posix()
                raise SystemExit(f'{relative} differs from FBP metadata. Run src/tools/generate_gui.py --browser-only.')
        else:
            with path.open('w', encoding='utf-8', newline='\n') as output:
                output.write(expected)
    print('Browser form and setting limits verified' if check else 'Browser form and setting limits generated')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--generator',default=shutil.which('wxformbuilder') or r'D:\Program Files\wxFormBuilder\wxFormBuilder.exe')
    parser.add_argument('--check',action='store_true')
    parser.add_argument('--browser-only', action='store_true',
                        help='Generate or check browser metadata without running wxFormBuilder.')
    args=parser.parse_args()
    if args.browser_only:
        write_browser_form(args.check)
        return
    for name in ('main_gui','index_table_gui','about_gui','source_selection_gui'):
        source=DESKTOP_LAYOUTS/f'{name}.fbp'
        if args.check:
            with tempfile.TemporaryDirectory() as directory:
                project=ET.parse(source)
                project.getroot().find('object').find("property[@name='path']").text='.'
                target=Path(directory)/source.name
                project.write(target,encoding='utf-8',xml_declaration=True)
                subprocess.run([args.generator,'-g',str(target)],check=True,cwd=directory)
                actual = source.with_suffix('.py').read_text(encoding='utf-8-sig').rstrip('\n')
                expected = target.with_suffix('.py').read_text(encoding='utf-8-sig').rstrip('\n')
                if actual!=expected:raise SystemExit(f'{name}.py differs from FBP output')
        else:
            subprocess.run([args.generator,'-g',str(source)],check=True,cwd=source.parent)
        print(name+': generated output verified' if args.check else name+': regenerated')
    write_browser_form(args.check)

if __name__=='__main__':main()
