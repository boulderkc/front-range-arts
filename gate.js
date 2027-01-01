(function () {
  const STORAGE_KEY = 'front_range_arts_unlocked';
  const PASS = 'caseytheater';

  if (sessionStorage.getItem(STORAGE_KEY) === '1') return;

  document.documentElement.style.visibility = 'hidden';

  const entry = prompt('Enter passphrase to view Front Range Arts:');
  if (entry === PASS) {
    sessionStorage.setItem(STORAGE_KEY, '1');
    document.documentElement.style.visibility = '';
  } else {
    const showAccessDenied = () => {
      document.title = 'Access denied';
      document.body.style.cssText =
        'font-family:system-ui,sans-serif;max-width:480px;margin:4rem auto;padding:0 1rem;color:#18181b;';
      document.body.innerHTML =
        '<h2>Access denied</h2><p>Refresh the page to try again.</p>';
      document.documentElement.style.visibility = 'visible';
    };

    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', showAccessDenied, { once: true });
    } else {
      showAccessDenied();
    }
  }
})();
