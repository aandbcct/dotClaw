// 固定读取范围，不接受页面或工具提供的脚本与选择器。
({controls, fixture, actions}) => {
  // 身份只绑定当前文档中的实际节点，克隆节点不会继承。
  const key = Symbol.for("dotclaw.browser.nodes");
  if (!document[key]) Object.defineProperty(document, key, {value: new WeakMap()});
  const nodes = {};
  const remember = (name, node) => {
    if (!document[key].has(node)) {
      document[key].set(node, crypto.getRandomValues(new Uint32Array(4)).join("-"));
    }
    nodes[name] = document[key].get(node);
  };
  const visible = node => node.checkVisibility({visibilityProperty: true, opacityProperty: true})
    && node.getClientRects().length > 0 && !node.closest("[hidden],[inert]");
  const elements = [];
  for (const [id, action] of Object.entries(controls)) {
    const nodes = document.querySelectorAll("#" + id);
    if (nodes.length !== 1 || !visible(nodes[0])) continue;
    const node = nodes[0];
    const selectors = {
      click: 'button[type="button"]',
      fill: 'input[type="search"]:not([readonly])',
      select: 'select:not([multiple])'
    };
    if (!node.matches(selectors[action]) || node.form || node.hasAttribute("form")
        || node.closest("[data-dotclaw-id],[data-dotclaw-action]")) continue;
    const label = node.getAttribute("aria-label") || node.labels?.[0]?.innerText || node.innerText;
    const element = {id, action, label: label.trim().slice(0, 120),
      disabled: node.matches(":disabled") || !!node.closest('[aria-disabled="true"]')};
    if (action !== "click") element.value = node.value.slice(0, 256);
    if (action === "select") element.options = Array.from(node.options).slice(0, 30)
      .filter(option => !option.matches(":disabled")).map(option =>
        ({value: option.value.slice(0, 256), label: option.label.slice(0, 120)}));
    elements.push(element);
    remember("control:" + id, node);
  }
  const links = [], targets = [], resultUrls = [];
  let truncated = false;
  for (const link of document.querySelectorAll("a[href]")) {
    if (!(link instanceof HTMLAnchorElement) || !visible(link) || !link.innerText.trim() || link.protocol !== "https:"
        || link.username || link.password || link.search || link.hash || link.href.length > 500) continue;
    if (links.length === 40) {
      truncated = true;
      break;
    }
    remember("link:" + links.length, link);
    links.push({title: link.innerText.trim().slice(0, 200), url: link.href});
    if (!link.closest('nav,header,footer,[role=navigation],[aria-current="page"]')) resultUrls.push(link.href);
  }
  if (actions.length) {
    for (const row of document.querySelectorAll("[data-dotclaw-id]")) {
      const id = row.dataset.dotclawId;
      if (!/^[a-zA-Z0-9_-]{1,64}$/.test(id) || !visible(row)
          || document.querySelectorAll('[data-dotclaw-id="' + id + '"]').length !== 1) continue;
      const labels = row.querySelectorAll(":scope > [data-dotclaw-summary]");
      if (labels.length !== 1 || !visible(labels[0])) continue;
      const summary = labels[0].innerText;
      if (!summary.trim() || summary.length > 512 || /[\r\n\u202a-\u202e\u2066-\u2069]/.test(summary)) continue;
      if (targets.length === 40) {
        truncated = true;
        break;
      }
      remember("row:" + id, row);
      remember("summary:" + id, labels[0]);
      const available = actions.filter(action => {
        const buttons = row.querySelectorAll(':scope > button[type="button"][data-dotclaw-action="' + action + '"]');
        if (buttons.length === 1) remember(action + ":" + id, buttons[0]);
        return buttons.length === 1 && !buttons[0].form && visible(buttons[0])
          && !buttons[0].matches(":disabled") && !buttons[0].closest('[aria-disabled="true"]');
      });
      targets.push({target_id: id, summary, actions: available});
    }
  }
  const text = [];
  for (const node of document.querySelectorAll("h1,h2,h3,p,[role=heading],[role=status]")) {
    if (visible(node) && node.innerText.trim()) text.push(node.innerText.trim().slice(0, 300));
    if (text.length === 12) break;
  }
  return {documentTime: performance.timeOrigin, title: document.title.slice(0, 200), text, elements, links, targets,
    nodes, resultUrls, truncated,
    busy: Array.from(document.querySelectorAll('[aria-busy="true"],[role=progressbar],progress:not([value])')).some(visible),
    version: /^\d{1,16}$/.test(document.body.dataset.dotclawVersion) ? document.body.dataset.dotclawVersion : "",
    scroll: Math.round(window.scrollY), page: fixture ? Number(document.querySelector("ol").dataset.page || 0) : null};
}
