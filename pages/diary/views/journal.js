/* 日记与生活：复合视图（今天 / 日记 / 小本本 / 熟悉度）。
   五区导航的第三区——四个既有视图原样复用（同一份工厂、同一份 ctx），
   这里只负责子页签切换与挂载调度；子页签状态记在本次挂载内，切区回来
   保持（和主层 tab 的行为一致由 app.js 的 mountedKey 机制兜底）。 */
(function (global) {
  "use strict";

  global.createJournalView = function createJournalView(ctx) {
    var SUBS = [
      { key: "life", title: "今天", make: global.createLifeView },
      { key: "diary", title: "日记", make: global.createDiaryView },
      { key: "notebook", title: "小本本", make: global.createNotebookView },
      { key: "affinity", title: "熟悉度", make: global.createAffinityView },
    ];
    var current = "life";
    var holder = null;
    var bar = null;
    var body = null;
    var view = null;

    function sub(key) {
      return SUBS.filter(function (item) { return item.key === key; })[0] || SUBS[0];
    }

    async function switchTo(key) {
      var item = sub(key);
      current = item.key;
      if (view && typeof view.unmount === "function") {
        try { view.unmount(); } catch (error) { /* 卸载异常不阻断切换 */ }
      }
      view = null;
      if (body) ctx.UI.clear(body);
      if (bar) {
        Array.prototype.forEach.call(bar.querySelectorAll("button"), function (el) {
          var on = el.dataset.key === current;
          el.className = "subtab" + (on ? " active" : "");
          el.setAttribute("aria-selected", on ? "true" : "false");
        });
      }
      view = item.make(ctx);
      view.mount(body);
      try {
        await view.refresh();
      } catch (error) {
        ctx.UI.clear(body);
        body.appendChild(ctx.UI.errorBox(String((error && error.message) || error)));
      }
    }

    return {
      mount: function (target) {
        holder = target;
        bar = ctx.UI.h("div", { class: "subtabs", role: "tablist", "aria-label": "日记与生活" });
        SUBS.forEach(function (item) {
          bar.appendChild(ctx.UI.h("button", {
            class: "subtab" + (item.key === current ? " active" : ""),
            "data-key": item.key,
            type: "button",
            role: "tab",
            "aria-selected": item.key === current ? "true" : "false",
            text: item.title,
            onclick: function () { switchTo(item.key); },
          }));
        });
        holder.appendChild(bar);
        body = ctx.UI.h("div", { class: "journal-body" });
        holder.appendChild(body);
      },
      refresh: async function () {
        if (!view) await switchTo(current);
        else await view.refresh();
      },
      unmount: function () {
        if (view && typeof view.unmount === "function") {
          try { view.unmount(); } catch (error) { /* 忽略 */ }
        }
        view = null;
        holder = null;
        bar = null;
        body = null;
      },
      hasUnsavedChanges: function () {
        return !!(view && typeof view.hasUnsavedChanges === "function" && view.hasUnsavedChanges());
      },
    };
  };
})(window);
