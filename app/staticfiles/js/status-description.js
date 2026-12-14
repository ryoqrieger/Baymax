/* Status page: fetch the AI description after the page has appeared.
   The page already shows the built-in text; if the AI answers, the text is swapped in.
   If anything goes wrong the built-in text simply stays. */
(function () {
  var card = document.querySelector('[data-describe-url]');
  if (!card || !window.fetch) { return; }
  var text = card.querySelector('[data-insight-text]');
  var label = card.querySelector('[data-insight-label]');
  if (!text) { return; }

  card.classList.add('insight-loading');
  fetch(card.getAttribute('data-describe-url'), {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'X-CSRFToken': card.getAttribute('data-csrf') || '', 'X-Requested-With': 'fetch' }
  }).then(function (response) {
    return response.ok ? response.json() : null;
  }).then(function (data) {
    if (data && data.from_ai && data.text) {
      text.textContent = data.text;
      if (label) { label.textContent = 'Baymax AI Insight'; }
    }
  }).catch(function () {
    /* keep the built-in text */
  }).then(function () {
    card.classList.remove('insight-loading');
  });
})();