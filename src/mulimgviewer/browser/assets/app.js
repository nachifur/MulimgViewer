'use strict';

async function init(){
 const responses=await Promise.all(['/settings','/layout'].map(path=>fetch(path,{headers})));
 if(responses.some(r=>!r.ok))throw Error('Unable to read the settings form');
 const [schema,layout]=await Promise.all(responses.map(r=>r.json()));
 viewportSteps=layout.viewport_steps;
 fitWindowMinimum=layout.fit_window_minimum;
 statusWidthPolicy=layout.status_width_policy;
 fitStatusFields();
 staticMenuShortcuts=layout.menu_shortcuts;
 sidebarKeyboardStep=layout.sidebar_keyboard_step;
 sidebarResize=layout.sidebar_resize;
 indexProbeSettings=layout.index_probe;
 indexPaneMinimum=layout.index_pane_minimum;
 indexBody.style.setProperty('--index-pane-minimum',indexPaneMinimum+'px');
 indexCopyError=layout.index_copy_error;
 saveControlConditions=layout.save_control_conditions;
 cachePolicyFields=layout.cache_policy_fields;
 draftDelay=layout.draft_delay_ms;
 commandErrorDuration=layout.command_error_duration_ms;
 buildSettingsForm(schema,layout.panes);
 buildMenus(layout.menus);
 buildAbout(layout.about);
 bindConfigurationControls();
 bindSaveControls();
 bindAlgorithms();
 bindStagedViewControls(layout.staged_view_controls);
 bindPlaybackSettings();
 bindCanvasSettings();
 setValues(initial);el('open').disabled=false;await language();await applyPreferences({},{restoreLayout:true});
}

let startupControlsPending=false;
run(async()=>{
 await init();
 startupControlsPending=true;
 wakePlaybackStatus();
});
update();
