(function () {
  const STORAGE_KEY = 'front_range_arts_unlocked';
  const PASS = 'caseytheater'; 

  if (sessionStorage.getItem(STORAGE_KEY) === '1') return;

  const entry = prompt('Enter passphrase to view Front Range Arts:');
  if (entry === PASS) {
    sessionStorage.setItem(STORAGE_KEY, '1');
  } else {
    document.documentElement.innerHTML =
      '<div style="font-family:system-ui,sans-serif;max-width:480px;margin:4rem auto;padding:0 1rem;color:#18181b;">' +
      '<h2>Access denied</h2>' +
      '<p>Refresh the page to try again.</p>' +
      '</div>';
    throw new Error('Unauthorized');
  }
})();
