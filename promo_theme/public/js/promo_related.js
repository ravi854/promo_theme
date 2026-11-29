frappe.ready(function () {
  var path = window.location.pathname.replace(/^\/+|\/+$/g, '');
  var nonDetailPaths = ['', 'home', 'promo_home', 'all-products', 'cart', 'request-for-quotation', 'contact', 'login', 'me', 'orders', 'quotations', 'invoices'];
  if (nonDetailPaths.indexOf(path) !== -1) return;

  if (!document.getElementById('psa-related-styles')) {
    var st = document.createElement('style');
    st.id = 'psa-related-styles';
    st.textContent = `
      #psa-you-may-also-like {
        max-width: 1200px;
        margin: 2.5rem auto 1.5rem auto;
        padding: 1.75rem 1rem 0 1rem;
        border-top: 1px solid #e2e8f0;
        clear: both;
      }
      #psa-you-may-also-like .psa-rel-head {
        display: flex;
        justify-content: space-between;
        align-items: center;
        margin-bottom: 1.15rem;
        gap: 12px;
      }
      #psa-you-may-also-like .psa-rel-head h3 {
        font-size: 1.25rem !important;
        font-weight: 800 !important;
        color: #132a2e !important;
        margin: 0 !important;
      }
      #psa-you-may-also-like .psa-rel-head a {
        font-size: 13px;
        font-weight: 700;
        color: #0f766e;
        text-decoration: none;
      }
      #psa-you-may-also-like .psa-rel-grid {
        display: grid;
        grid-template-columns: repeat(4, minmax(0, 1fr));
        gap: 16px;
      }
      @media (max-width: 992px) {
        #psa-you-may-also-like .psa-rel-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      }
      @media (max-width: 520px) {
        #psa-you-may-also-like .psa-rel-grid { grid-template-columns: 1fr; }
      }
      .psa-rel-card {
        background: #ffffff;
        border: 1px solid #e2e8f0;
        border-radius: 12px;
        overflow: hidden;
        display: flex;
        flex-direction: column;
        transition: transform 0.18s ease, box-shadow 0.18s ease, border-color 0.18s ease;
      }
      .psa-rel-card:hover {
        transform: translateY(-3px);
        border-color: #0f766e;
        box-shadow: 0 10px 22px rgba(15, 118, 110, 0.12);
      }
      .psa-rel-img-wrap {
        height: 185px;
        background: #f8fafc;
        display: flex;
        align-items: center;
        justify-content: center;
        padding: 12px;
        border-bottom: 1px solid #f1f5f9;
      }
      .psa-rel-img-wrap img {
        max-height: 100%;
        max-width: 100%;
        object-fit: contain;
        transition: opacity 0.2s ease;
      }
      .psa-rel-noimg {
        font-size: 12px;
        color: #94a3b8;
        font-weight: 600;
      }
      .psa-rel-body {
        padding: 12px 14px 14px;
        display: flex;
        flex-direction: column;
        flex: 1;
      }
      .psa-rel-title {
        font-size: 14px;
        font-weight: 700;
        color: #132a2e;
        margin-bottom: 4px;
        display: -webkit-box;
        -webkit-line-clamp: 2;
        -webkit-box-orient: vertical;
        overflow: hidden;
      }
      .psa-rel-sku {
        font-size: 11px;
        color: #64748b;
        margin-bottom: 8px;
      }
      .psa-rel-price {
        font-size: 14px;
        font-weight: 800;
        color: #0f766e;
        margin-bottom: 10px;
        margin-top: auto;
      }
      .psa-rel-btn {
        display: block;
        text-align: center;
        background: #f0fdfa;
        color: #0f766e;
        border: 1px solid #99f6e4;
        border-radius: 7px;
        padding: 7px 10px;
        font-size: 12.5px;
        font-weight: 700;
        text-decoration: none !important;
        transition: all 0.15s ease;
      }
      .psa-rel-card:hover .psa-rel-btn {
        background: #0f766e;
        color: #ffffff;
        border-color: #0f766e;
      }
    `;
    document.head.appendChild(st);
  }

  var mountRelatedSection = function () {
    if (document.getElementById('psa-you-may-also-like') || document.body.dataset.psaRelatedLoaded === '1') return;
    var productContainer = document.querySelector('.item-details, .product-details, .page_content, main');
    if (!productContainer) return;

    document.body.dataset.psaRelatedLoaded = '1';

    frappe.call({
      method: 'promo_theme.api.get_related_products',
      args: { route: path, limit: 4 },
      callback: function (r) {
        var items = (r && r.message) || [];
        if (!items.length || document.getElementById('psa-you-may-also-like')) return;

        var sec = document.createElement('section');
        sec.id = 'psa-you-may-also-like';

        var cardsHtml = items.map(function (it) {
          var imgHtml = it.image
            ? '<img src="' + frappe.utils.escape_html(it.image) + '" data-orig="' + frappe.utils.escape_html(it.image) + '" data-hover="' + frappe.utils.escape_html(it.hover_image || '') + '" alt="' + frappe.utils.escape_html(it.title) + '">'
            : '<span class="psa-rel-noimg">No Image</span>';
          var priceHtml = it.formatted_price
            ? '<div class="psa-rel-price">' + frappe.utils.escape_html(it.formatted_price) + ' <span style="font-size:11px;font-weight:500;color:#64748b;">ex VAT</span></div>'
            : '<div class="psa-rel-price" style="font-size:12.5px;color:#475569;">Request Bulk Quote</div>';

          return (
            '<div class="psa-rel-card">' +
              '<a href="' + frappe.utils.escape_html(it.route) + '" class="psa-rel-img-wrap">' + imgHtml + '</a>' +
              '<div class="psa-rel-body">' +
                '<a href="' + frappe.utils.escape_html(it.route) + '" class="psa-rel-title">' + frappe.utils.escape_html(it.title) + '</a>' +
                '<div class="psa-rel-sku">SKU: ' + frappe.utils.escape_html(it.item_code) + '</div>' +
                priceHtml +
                '<a href="' + frappe.utils.escape_html(it.route) + '" class="psa-rel-btn">View &amp; Quote</a>' +
              '</div>' +
            '</div>'
          );
        }).join('');

        sec.innerHTML =
          '<div class="psa-rel-head">' +
            '<h3>You May Also Like</h3>' +
            '<a href="/all-products">Browse Full Catalogue &rarr;</a>' +
          '</div>' +
          '<div class="psa-rel-grid">' + cardsHtml + '</div>';

        // Hover secondary image swap on related cards
        sec.querySelectorAll('.psa-rel-card').forEach(function (card) {
          var img = card.querySelector('img');
          if (!img) return;
          var hoverSrc = img.getAttribute('data-hover');
          var origSrc = img.getAttribute('data-orig');
          if (!hoverSrc || hoverSrc === origSrc) return;
          var pre = new Image();
          pre.src = hoverSrc;
          card.addEventListener('mouseenter', function () { img.src = hoverSrc; });
          card.addEventListener('mouseleave', function () { img.src = origSrc; });
        });

        var footer = document.querySelector('footer, .web-footer');
        if (footer && footer.parentNode) {
          footer.parentNode.insertBefore(sec, footer);
        } else {
          productContainer.appendChild(sec);
        }
      }
    });
  };

  mountRelatedSection();
  setTimeout(mountRelatedSection, 500);
});
