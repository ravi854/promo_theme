(function () {
  if (!window.location.pathname.startsWith('/crm')) return;

  var LS_KEY = 'psa_crm_last_notif_id';
  var LS_SOUND = 'psa_crm_sound_enabled';
  var audioCtx = null;

  function unlockAudio() {
    try {
      var Ctx = window.AudioContext || window.webkitAudioContext;
      if (Ctx && !audioCtx) audioCtx = new Ctx();
      if (audioCtx && audioCtx.state === 'suspended') audioCtx.resume();
    } catch (e) {}
  }

  ['click', 'keydown', 'touchstart'].forEach(function (evt) {
    document.addEventListener(evt, unlockAudio, { passive: true });
  });

  window.playCrmChime = function () {
    try {
      unlockAudio();
      if (!audioCtx) return;
      var now = audioCtx.currentTime;
      [880, 1174.66, 1318.5].forEach(function (freq, idx) {
        var osc = audioCtx.createOscillator();
        var gain = audioCtx.createGain();
        osc.type = 'triangle';
        osc.frequency.setValueAtTime(freq, now + idx * 0.13);
        gain.gain.setValueAtTime(0.001, now + idx * 0.13);
        gain.gain.exponentialRampToValueAtTime(0.35, now + idx * 0.13 + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.0001, now + idx * 0.13 + 0.42);
        osc.connect(gain);
        gain.connect(audioCtx.destination);
        osc.start(now + idx * 0.13);
        osc.stop(now + idx * 0.13 + 0.44);
      });
    } catch (e) {}
  };

  function ensureSoundTestPill() {
    if (document.getElementById('psa-crm-sound-pill')) return;
    var pill = document.createElement('button');
    pill.id = 'psa-crm-sound-pill';
    pill.type = 'button';
    pill.title = 'Click once to test & unlock order alert sound';
    var savedOn = false;
    try { savedOn = localStorage.getItem(LS_SOUND) === '1'; } catch (e) {}
    pill.textContent = savedOn ? '🔔 Sound Active' : '🔔 Alert Sound';
    pill.style.cssText = 'position:fixed;bottom:14px;right:14px;z-index:9999;background:#0f766e;color:#fff;border:none;border-radius:999px;padding:6px 12px;font-size:12px;font-weight:600;box-shadow:0 4px 12px rgba(0,0,0,0.15);cursor:pointer;';
    pill.addEventListener('click', function () {
      try { localStorage.setItem(LS_SOUND, '1'); } catch (e) {}
      window.playCrmChime();
      pill.textContent = '🔔 Sound Active';
    });
    document.body.appendChild(pill);
  }

  function showToastBanner(text) {
    var existing = document.getElementById('psa-crm-live-toast');
    if (existing) existing.remove();
    var toast = document.createElement('div');
    toast.id = 'psa-crm-live-toast';
    toast.style.cssText = 'position:fixed;top:16px;right:16px;z-index:10000;background:#0f766e;color:#fff;padding:12px 16px;border-radius:10px;font-size:13px;font-weight:600;box-shadow:0 10px 25px rgba(0,0,0,0.2);max-width:360px;cursor:pointer;';
    toast.textContent = text || 'New Order Notification Received';
    toast.addEventListener('click', function () {
      toast.remove();
      var btn = document.getElementById('notifications-btn');
      if (btn) btn.click();
    });
    document.body.appendChild(toast);
    setTimeout(function () { if (toast.parentNode) toast.remove(); }, 9000);
  }

  function checkCrmNotifications() {
    var url = '/api/resource/CRM%20Notification?fields=' +
      encodeURIComponent('["name","read","notification_text","creation"]') +
      '&order_by=' + encodeURIComponent('creation desc') +
      '&limit_page_length=20';

    fetch(url, {
      method: 'GET',
      credentials: 'same-origin'
    })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d || !Array.isArray(d.data)) return;
        var list = d.data;
        var unread = list.filter(function (n) { return !n.read; }).length;
        var topId = list.length ? String(list[0].name || '') : '';
        var topText = list.length ? String(list[0].notification_text || '') : '';
        var btn = document.getElementById('notifications-btn');

        if (btn) {
          var badge = btn.querySelector('.psa-crm-unread-badge');
          if (unread > 0) {
            if (!badge) {
              badge = document.createElement('span');
              badge.className = 'psa-crm-unread-badge';
              badge.style.cssText = 'position:absolute;top:5px;right:7px;min-width:16px;height:16px;padding:0 4px;border-radius:99px;background:#0f766e;color:#fff;font-size:10px;font-weight:700;display:flex;align-items:center;justify-content:center;pointer-events:none;z-index:10;';
              btn.style.position = 'relative';
              btn.appendChild(badge);
            }
            badge.textContent = unread > 9 ? '9+' : String(unread);
          } else if (badge) {
            badge.remove();
          }
        }

        var prevId = null;
        try { prevId = localStorage.getItem(LS_KEY); } catch (e) {}

        if (topId) {
          if (prevId !== null && prevId !== topId) {
            window.playCrmChime();
            showToastBanner(topText);
            // Force Frappe CRM notifications store to refresh automatically without manual F5
            if (btn) {
              btn.click();
            }
          }
          try { localStorage.setItem(LS_KEY, topId); } catch (e) {}
        } else if (prevId === null) {
          try { localStorage.setItem(LS_KEY, ''); } catch (e) {}
        }
      })
      .catch(function () {});
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', ensureSoundTestPill);
  } else {
    ensureSoundTestPill();
  }
  setTimeout(checkCrmNotifications, 1000);
  setInterval(checkCrmNotifications, 5000);
})();
