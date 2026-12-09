(() => {
  const versionRoot = location.pathname.match(/^\/zh-cn\/[^/]+\//)?.[0];
  const languages = document.querySelector('meta[name="mulimgviewer-manual-languages"]')
    ?.content.split(" ");
  if (!versionRoot || !languages?.length) return;

  const page = location.pathname.slice(versionRoot.length);
  const translatedPage = page.match(/^i18n\/([^/]+)\/(.*)$/);
  const currentLanguage = translatedPage?.[1] ?? "zh_CN";
  if (!languages.includes(currentLanguage)) return;

  const languagePrefix = code => code === "zh_CN" ? "" : `i18n/${code}/`;

  function addManualLanguages(data) {
    const flyout = document.querySelector("readthedocs-flyout");
    const config = flyout?.config;
    if (data?.projects?.current?.slug !== "mulimgviewer" ||
        typeof flyout?.loadConfig !== "function" || !config?.projects?.current) return;

    const project = config.projects.current;
    const makeLanguage = code => ({
      ...project,
      slug: code === currentLanguage ? project.slug : `mulimgviewer-manual-${code}`,
      language: { code: code === "zh_CN" ? "zh-cn" : code, name: code },
      urls: {
        ...project.urls,
        documentation: new URL(versionRoot + languagePrefix(code), location.origin).href,
      },
    });

    // The native flyout uses one resolver filename for both kinds of links.
    // Keep the filename relative to the manual and restore the locale on version URLs.
    const prefix = languagePrefix(currentLanguage);
    const versions = config.versions.active.map(version => {
      const url = version.urls.documentation;
      if (!prefix || !url || url.endsWith("/" + prefix)) return version;
      return {
        ...version,
        urls: { ...version.urls, documentation: new URL(prefix, url).href },
      };
    });
    flyout.loadConfig({
      ...config,
      projects: {
        ...config.projects,
        current: makeLanguage(currentLanguage),
        translations: languages.filter(code => code !== currentLanguage).map(makeLanguage),
      },
      versions: { ...config.versions, active: versions },
      readthedocs: {
        ...config.readthedocs,
        resolver: { ...config.readthedocs.resolver, filename: "/" + (translatedPage?.[2] ?? page) },
      },
    });
  }

  document.addEventListener("readthedocs-addons-data-ready", event => {
    addManualLanguages(event.detail.data());
  });
  addManualLanguages(globalThis.ReadTheDocsEventData?.data());
})();
