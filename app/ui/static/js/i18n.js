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
      const idx = count === 1 ? 0 : Math.min(1, entry.length - 1);
      text = entry[idx];
    } else {
      text = count === 1 ? singular : plural;
    }
    const params = Object.assign({ num: count }, vars || {});
    return interpolate(text, params);
  };
})();
