'use strict';

async function init(){
 // Build/bind the UI once after all startup reads succeed.
 const [schema,layout,translation,preferences]=await Promise.all([
  ...['/settings','/layout'].map(path=>readWithRetry(async()=>{
   const response=await fetch(path,{headers});
   if(!response.ok){
    const error=Error(await response.text()||response.statusText);error.status=response.status;throw error;
   }
   return response.json();
  })),
  readWithRetry(()=>request('/language',{})),
  readWithRetry(()=>request('/preferences',{}))
 ]);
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
 restoreSections(preferences.settings_sections);
 buildMenus(layout.menus);
 buildAbout(layout.about);
 bindConfigurationControls();
 bindSaveControls();
 bindAlgorithms();
 bindStagedViewControls(layout.staged_view_controls);
 bindPlaybackSettings();
 bindCanvasSettings();
 setValues(initial);
 await presentLanguage(translation);
 presentPreferences(preferences,{restoreLayout:true});
 el('open').disabled=false;
}

let startupControlsPending=false;
run(async()=>{
 await init();
 startupControlsPending=true;
 wakePlaybackStatus();
});
update();
