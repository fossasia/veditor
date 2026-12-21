(function() {
  function interpolate(text, vars) {
    if (!vars) return text;
    return text.replace(/%\(([^)]+)\)[sd]/g, (match, key) => (
      Object.prototype.hasOwnProperty.call(vars, key) ? String(vars[key]) : match
    ));
  }

  window.t = function(key, vars) {
    const catalog = window.VEDITOR_I18N || {};
    const translated = typeof catalog[key] === 'string' ? catalog[key] : key;
    return interpolate(translated, vars);
  };

  window.nt = function(singular, plural, count, vars) {
    const catalog = window.VEDITOR_I18N || {};
    const entry = catalog[singular];
    let text;
    if (Array.isArray(entry) && entry.length > 0) {
      const pluralFn = typeof window.VEDITOR_I18N_PLURAL === 'function'
        ? window.VEDITOR_I18N_PLURAL
        : (n) => (n === 1 ? 0 : 1);
      const rawIdx = Number(pluralFn(count));
      const idx = Number.isInteger(rawIdx) && rawIdx >= 0 && rawIdx < entry.length ? rawIdx : 0;
      text = entry[idx];
    } else {
      text = count === 1 ? singular : plural;
    }
    const params = Object.assign({ num: count }, vars || {});
    return interpolate(text, params);
  };
})();
