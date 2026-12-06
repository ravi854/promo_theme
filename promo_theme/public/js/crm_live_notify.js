(function () {
  if (!window.location.pathname.startsWith('/crm')) return;

  var lastUnread = null;

  function checkCrmNotifications() {
    if (document.hidden) return;
    fetch('/api/method/crm.api.notification.get_notifications', {
      method: 'POST',
      credentials: 'same-origin',
      headers: {
        'Content-Type': 'application/json',
        'X-Frappe-CSRF-Token': window.csrf_token || ''
      }
    })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d || !Array.isArray(d.message)) return;
        var unread = d.message.filter(function (n) { return !n.read; }).length;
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

        if (lastUnread !== null && unread > lastUnread && btn) {
          // If the notifications drawer is currently open, toggle it to force Vue to reload the list
          var drawerVisible = Array.from(document.querySelectorAll('div')).some(function (el) {
            return el.textContent && el.textContent.indexOf('Notifications') !== -1 && el.style && el.style.minWidth === '350px';
          });
          if (drawerVisible) {
            btn.click();
            setTimeout(function () { btn.click(); }, 80);
          }
        }
        lastUnread = unread;
      })
      .catch(function () {});
  }

  setTimeout(checkCrmNotifications, 2500);
  setInterval(checkCrmNotifications, 10000);
})();
