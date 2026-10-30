/* 连接：v3 陪伴设备（contracts/companion-v3）的配对与撤销。
   - 内核状态卡：就绪 / 未就绪与原因（未就绪仍可看设备，但不能新配对）。
   - 监听器状态：host/port 与最近一次错误。
   - 设备列表：撤销即时生效；凭据只在签发响应里显示一次，不缓存、不重放。
   客户端不能自报实例/角色/主体——这里的每张表单都是服务端绑定的输入，不是身份声明。 */
(function (global) {
  "use strict";

  global.createConnectionView = function createConnectionView(ctx) {
    var UI = ctx.UI;
    var holder = null;
    var data = null;
    var credShown = null;   /* 一次性凭据：仅本次渲染可见 */

    function kernelBox() {
      var kernel = (data && data.kernel) || {};
      var ready = kernel.state === "ready";
      return UI.h("div", { class: "card panel" }, [
        UI.h("h3", { text: "陪伴内核" }),
        UI.h("div", { class: "row-sub", text: ready
          ? "就绪：设备聊天与主动生成使用她的新角色。"
          : "未就绪：" + (kernel.reason || "未知原因") + "。设备凭据仍可校验，但新聊天会被明确拒绝。" }),
      ]);
    }

    function listenerBox() {
      var listener = (data && data.listener) || {};
      var lines = [];
      lines.push("监听器：" + (listener.running ? "运行中" : "未运行") +
        "（配置 " + listener.configured_host + ":" + listener.configured_port +
        (listener.running ? "，实际 " + listener.host + ":" + listener.port : "") + "）");
      if (listener.error) lines.push("最近错误：" + listener.error);
      lines.push("协议：v3（capabilities / chat / turns / state）；不支持也不探测 v1/v2。");
      return UI.h("div", { class: "card panel" }, [
        UI.h("h3", { text: "设备监听器" }),
        lines.map(function (line) { return UI.h("div", { class: "row-sub", text: line }); }),
      ]);
    }

    function pairBox() {
      var kernel = (data && data.kernel) || {};
      var characters = (data && data.characters) || [];
      var subjects = (data && data.subjects) || [];
      var box = UI.h("div", { class: "card panel" }, [UI.h("h3", { text: "配对新设备" })]);
      if (kernel.state !== "ready") {
        box.appendChild(UI.empty("内核未就绪，不能配对新设备。"));
        return box;
      }
      if (data.characters_error) {
        box.appendChild(UI.errorBox(data.characters_error));
        return box;
      }
      if (!characters.length) {
        box.appendChild(UI.empty("先在「角色与记忆」创建角色，再回来配对设备。"));
        return box;
      }
      if (!subjects.length) {
        box.appendChild(UI.empty("该实例还没有获准联系人（最亲密名单）：先在设置里配置 love_peers。"));
        return box;
      }
      var charSel = UI.h("select", { class: "who-picker", "aria-label": "绑定角色" },
        characters.map(function (role) {
          var opt = UI.h("option", { value: role.character_id,
            text: (role.display_name || role.character_id) + (role.enabled ? "" : "（已停用）") });
          return opt;
        }));
      var subSel = UI.h("select", { class: "who-picker", "aria-label": "绑定主体" },
        subjects.map(function (subject) {
          return UI.h("option", { value: subject, text: subject });
        }));
      var name = UI.h("input", { class: "set-input", maxlength: 60, placeholder: "设备名（如：书桌电脑）" });
      box.appendChild(UI.h("div", { class: "set-row" }, [UI.h("label", { class: "set-label", text: "角色" }), charSel]));
      box.appendChild(UI.h("div", { class: "set-row" }, [UI.h("label", { class: "set-label", text: "主体" }), subSel]));
      box.appendChild(UI.h("div", { class: "set-row" }, [UI.h("label", { class: "set-label", text: "设备名" }), name]));
      box.appendChild(UI.h("div", { class: "row-actions" }, [UI.h("button", {
        class: "btn btn-sm btn-primary", type: "button", text: "签发凭据",
        onclick: async function () {
          try {
            var result = await ctx.apiPost("petV3DeviceIssue", {
              character_id: charSel.value, subject_id: subSel.value, name: name.value,
            });
            if (result && result.ok) {
              credShown = String(result.credential || "");
              ctx.toast("已签发：凭据只显示这一次");
              await refresh();
            } else {
              ctx.toast(String((result && result.error) || "签发未成功"), true);
            }
          } catch (error) {
            ctx.toast(String((error && error.message) || error), true);
          }
        },
      })]));
      box.appendChild(UI.h("div", { class: "sub",
        text: "凭据磁盘只存哈希、仅签发响应显示一次；撤销即时生效。设备凭据不能访问管理 API。" }));
      return box;
    }

    function deviceList() {
      var devices = (data && data.devices) || [];
      var box = UI.h("div", { class: "card panel" }, [
        UI.h("h3", { text: "已配对设备（" + devices.length + "）" }),
      ]);
      if (!devices.length) box.appendChild(UI.empty("还没有设备。"));
      devices.forEach(function (device) {
        box.appendChild(UI.h("div", { class: "row" }, [
          UI.h("div", { class: "row-main" }, [
            UI.h("div", { class: "row-title", text: device.name || device.device_id }),
            UI.h("div", { class: "row-sub",
              text: device.device_id + " · 角色 " + (device.character_id || "?") + " · 主体 " + (device.subject_id || "?") +
                " · 权限 " + (device.permissions || []).join("/") }),
          ]),
          UI.h("div", { class: "row-actions" }, [UI.h("button", {
            class: "btn btn-sm btn-danger", type: "button", text: "撤销",
            onclick: async function () {
              try {
                var result = await ctx.apiPost("petV3DeviceRevoke", { device_id: device.device_id });
                if (result && result.ok) {
                  ctx.toast("已撤销：该设备凭据立即失效");
                  await refresh();
                } else {
                  ctx.toast(String((result && result.error) || "撤销未成功"), true);
                }
              } catch (error) {
                ctx.toast(String((error && error.message) || error), true);
              }
            },
          })]),
        ]));
      });
      return box;
    }

    function credentialBox() {
      if (!credShown) return null;
      var box = UI.h("div", { class: "card panel" }, [
        UI.h("h3", { text: "一次性设备凭据" }),
        UI.h("div", { class: "sub", text: "现在复制到客户端保存（Electron safeStorage）。关闭本页后无法再次查看；泄露请在上面撤销。" }),
        UI.h("div", { class: "kv" }, [UI.h("b", { text: credShown })]),
      ]);
      credShown = null;
      return box;
    }

    function render() {
      if (!holder) return;
      UI.clear(holder);
      if (!data) {
        holder.appendChild(UI.h("div", { class: "sub", text: "正在读取…" }));
        return;
      }
      if (!data.ok) {
        holder.appendChild(UI.errorBox(data.error || "读取失败"));
        return;
      }
      [kernelBox(), listenerBox(), credentialBox(), pairBox(), deviceList()]
        .forEach(function (box) { if (box) holder.appendChild(box); });
    }

    async function refresh() {
      if (!holder) return;
      try {
        data = await ctx.apiGet("petV3Devices", {});
      } catch (error) {
        data = { ok: false, error: String((error && error.message) || error) };
      }
      render();
    }

    return {
      mount: function (target) { holder = target; },
      refresh: refresh,
      unmount: function () { holder = null; data = null; credShown = null; },
    };
  };
})(window);
