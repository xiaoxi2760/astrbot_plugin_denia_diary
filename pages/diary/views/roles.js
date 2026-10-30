/* 角色与记忆：陪伴内核（A）公共方法的管理面板。
   - 角色：从空状态创建全新人设；改显示名 / 人设 / 风格 / 关系边界；启用停用。
     显示名与风格修改不改变角色身份或清空历史（服务端保证）。
   - 记忆：人物事实的查看 / 更正 / 归档 / 恢复；归属由服务端按实例/角色/主体解析。
   所有写操作带 expected_revision；内核返回冲突（409）时提示刷新重试，不悄悄覆盖。
   内核未就绪时整页显示原因——绝不假装可用。 */
(function (global) {
  "use strict";

  global.createRolesView = function createRolesView(ctx) {
    var UI = ctx.UI;
    var holder = null;
    var section = "roles";          /* roles | memories */
    var roles = [];
    var kernel = null;
    var selectedId = "";
    var dirty = false;              /* 角色表单未保存 */
    var memDirty = false;           /* 记忆内联编辑未保存 */
    var memCharacter = "";
    var memQuery = "";
    var memHost = null;
    var access = null;             /* 名单快照：{chat_roster_mode, chat_roster, intimate} */
    var accessDirty = false;
    var defaultCharacterId = "";   /* 本实例的默认角色（QQ 接管与主动消息用它） */

    function conflictHint(message) {
      var text = String(message || "");
      return text.indexOf("conflict") >= 0 || text.indexOf("冲突") >= 0 || text.indexOf("revision") >= 0;
    }

    /* ---- 角色区 ---- */

    function roleForm(role) {
      var isNew = !role;
      var name = UI.h("input", {
        class: "set-input", maxlength: 64,
        placeholder: "她的名字（显示用）", value: role ? role.display_name : "",
        oninput: function () { dirty = true; },
      });
      var persona = UI.h("textarea", {
        class: "set-input", rows: 8, style: "width:100%;resize:vertical;",
        placeholder: "身份与背景、性格……全新的人设正文，不读取任何旧预设",
        oninput: function () { dirty = true; },
      }, role ? role.persona_text : "");
      var style = UI.h("textarea", {
        class: "set-input", rows: 5, style: "width:100%;resize:vertical;",
        placeholder: "说话风格：语气、称呼、长短偏好……",
        oninput: function () { dirty = true; },
      }, role ? role.style_text : "");
      var bounds = UI.h("textarea", {
        class: "set-input", rows: 4, style: "width:100%;resize:vertical;",
        placeholder: "关系边界：什么可以做、什么绝不碰……",
        oninput: function () { dirty = true; },
      }, role ? role.relationship_boundaries : "");
      var save = UI.h("button", {
        class: "btn btn-sm btn-primary", type: "button", text: isNew ? "创建角色" : "保存修改",
        onclick: async function () {
          try {
            if (isNew) {
              await ctx.apiPost("companionRoleCreate", {
                display_name: name.value, persona_text: persona.value,
                style_text: style.value, relationship_boundaries: bounds.value,
              });
              ctx.toast("角色已创建，服务端生成了稳定 ID");
            } else {
              await ctx.apiPost("companionRoleUpdate", {
                character_id: role.character_id,
                expected_revision: role.revision,
                changes: {
                  display_name: name.value, persona_text: persona.value,
                  style_text: style.value, relationship_boundaries: bounds.value,
                },
              });
              ctx.toast("已保存（角色身份与历史不变）");
            }
            dirty = false;
            await refresh();
          } catch (error) {
            ctx.toast(String((error && error.message) || error), true);
            if (conflictHint(error && error.message)) {
              ctx.toast("角色刚被别处修改过，已刷新到最新版本；请核对后再保存。", true);
              await refresh();
            }
          }
        },
      });
      var cancel = UI.h("button", {
        class: "btn btn-sm", type: "button", text: isNew ? "清空" : "放弃修改",
        onclick: function () { dirty = false; render(); },
      });
      return UI.h("div", { class: "card panel" }, [
        UI.h("h3", { text: isNew ? "从空状态创建全新角色" : "编辑角色：" + (role.display_name || role.character_id) }),
        UI.h("div", { class: "sub", text: isNew
          ? "服务端生成稳定的 character_id；改名不改身份，换风格不分裂记忆。"
          : "角色 ID：" + role.character_id + " · revision " + role.revision + (role.enabled ? "" : " · 已停用") }),
        UI.h("div", { class: "set-row" }, [UI.h("label", { class: "set-label", text: "名称" }), name]),
        UI.h("div", { class: "set-row" }, [UI.h("label", { class: "set-label", text: "人设正文" }), persona]),
        UI.h("div", { class: "set-row" }, [UI.h("label", { class: "set-label", text: "说话风格" }), style]),
        UI.h("div", { class: "set-row" }, [UI.h("label", { class: "set-label", text: "关系边界" }), bounds]),
        UI.h("div", { class: "row-actions" }, [save, cancel]),
      ]);
    }

    function roleRow(role) {
      var isDefault = defaultCharacterId === role.character_id;
      return UI.h("div", { class: "row" }, [
        UI.h("div", { class: "row-main" }, [
          UI.h("div", { class: "row-title", text: (role.display_name || "（未命名）") + (role.enabled ? "" : "（已停用）") }),
          UI.h("div", { class: "row-sub", text: role.character_id + " · revision " + role.revision + (isDefault ? " · 默认角色" : "") }),
        ]),
        UI.h("div", { class: "row-actions" }, [
          UI.h("button", { class: "btn btn-sm", type: "button", text: isDefault ? "默认角色" : "设为默认",
            onclick: async function () {
              if (isDefault) {
                ctx.toast("她已经是本实例的默认角色（QQ 接管与主动消息都用她）");
                return;
              }
              try {
                var result = await ctx.apiPost("companionDefaultCharacterSet", { character_id: role.character_id });
                // 服务端拒绝时不谎报成功
                if (result && result.ok === false) {
                  throw new Error(String(result.error || "默认角色设置未成功，请刷新后重试。"));
                }
                ctx.toast("已设为默认角色：QQ 接管与主动消息都用她");
                await refresh();
              } catch (error) {
                ctx.toast(String((error && error.message) || error), true);
                await refresh();
              }
            } }),
          UI.h("button", { class: "btn btn-sm", type: "button", text: "编辑",
            onclick: function () { selectedId = role.character_id; dirty = false; render(); } }),
          UI.h("button", { class: "btn btn-sm", type: "button", text: role.enabled ? "停用" : "启用",
            onclick: async function () {
              try {
                await ctx.apiPost("companionRoleUpdate", {
                  character_id: role.character_id, expected_revision: role.revision,
                  changes: { enabled: !role.enabled },
                });
                ctx.toast(role.enabled ? "已停用：这个角色不再接手新对话" : "已启用");
                await refresh();
              } catch (error) {
                ctx.toast(String((error && error.message) || error), true);
                await refresh();
              }
            } }),
        ]),
      ]);
    }

    function renderRoles() {
      var editing = roles.filter(function (item) { return item.character_id === selectedId; })[0] || null;
      var list = UI.h("div", { class: "card panel" }, [UI.h("h3", { text: "角色（" + roles.length + "）" })]);
      if (!roles.length) list.appendChild(UI.empty("还没有角色——用下面的表单从空状态创建。"));
      roles.forEach(function (role) { list.appendChild(roleRow(role)); });
      holder.appendChild(list);
      holder.appendChild(roleForm(editing));
    }

    /* ---- 记忆区 ---- */

    function memoryRow(item) {
      var row = UI.h("div", { class: "row" }, [
        UI.h("div", { class: "row-main" }, [
          UI.h("div", { class: "row-title" + (item.archived ? " tag-done" : ""),
            text: (item.archived ? "（已归档）" : "") + (item.text || "（空）") }),
          UI.h("div", { class: "row-sub",
            text: item.memory_id + " · 来源 " + (item.source || "?") + " · 可见 " + (item.visibility || "private") + " · revision " + item.revision }),
        ]),
      ]);
      var actions = UI.h("div", { class: "row-actions" });
      var closeEdit = UI.h("button", { class: "btn btn-sm", type: "button", text: "取消",
        onclick: function () { memDirty = false; renderMemories(); } });
      actions.appendChild(UI.h("button", { class: "btn btn-sm", type: "button", text: "更正",
        onclick: function () {
          var input = UI.h("input", { class: "set-input", maxlength: 500, value: item.text,
            oninput: function () { memDirty = true; } });
          var save = UI.h("button", { class: "btn btn-sm btn-primary", type: "button", text: "保存更正",
            onclick: async function () {
              try {
                await ctx.apiPost("companionMemoryUpdate", {
                  character_id: memCharacter, subject_id: ctx.who(),
                  memory_id: item.memory_id, expected_revision: item.revision,
                  changes: { text: input.value },
                });
                ctx.toast("已更正");
                memDirty = false;
                await refresh();
              } catch (error) {
                ctx.toast(String((error && error.message) || error), true);
                if (conflictHint(error && error.message)) await refresh();
              }
            } });
          UI.clear(row);
          row.appendChild(UI.h("div", { class: "row-main" }, [input]));
          row.appendChild(UI.h("div", { class: "row-actions" }, [save, closeEdit]));
        } }));
      if (item.archived) {
        actions.appendChild(UI.h("button", { class: "btn btn-sm", type: "button", text: "恢复",
          onclick: async function () {
            try {
              await ctx.apiPost("companionMemoryRestore", {
                character_id: memCharacter, subject_id: ctx.who(),
                memory_id: item.memory_id, expected_revision: item.revision,
              });
              ctx.toast("已恢复");
              await refresh();
            } catch (error) { ctx.toast(String((error && error.message) || error), true); if (conflictHint(error && error.message)) await refresh(); }
          } }));
      } else {
        actions.appendChild(UI.h("button", { class: "btn btn-sm btn-danger", type: "button", text: "归档",
          onclick: async function () {
            try {
              await ctx.apiPost("companionMemoryArchive", {
                character_id: memCharacter, subject_id: ctx.who(),
                memory_id: item.memory_id, expected_revision: item.revision,
              });
              ctx.toast("已归档（不再进入她的召回）");
              await refresh();
            } catch (error) { ctx.toast(String((error && error.message) || error), true); if (conflictHint(error && error.message)) await refresh(); }
          } }));
      }
      row.appendChild(actions);
      return row;
    }

    function renderMemories() {
      var box = UI.h("div", { class: "card panel" }, [UI.h("h3", { text: "人物记忆" })]);
      if (!roles.length) {
        box.appendChild(UI.empty("先创建一个角色，才能管理它的人物记忆。"));
        holder.appendChild(box);
        return;
      }
      if (!roles.some(function (item) { return item.character_id === memCharacter; })) {
        memCharacter = roles[0].character_id;
      }
      var picker = UI.h("select", { class: "who-picker", "aria-label": "选择角色" },
        roles.map(function (role) {
          var opt = UI.h("option", { value: role.character_id, text: role.display_name || role.character_id });
          if (role.character_id === memCharacter) opt.selected = true;
          return opt;
        }));
      picker.addEventListener("change", function () { memCharacter = picker.value; memDirty = false; refresh(); });
      var search = UI.h("input", { class: "set-input", maxlength: 100, placeholder: "关键词（留空＝最近记忆）",
        value: memQuery, oninput: function () { memQuery = search.value; } });
      box.appendChild(UI.h("div", { class: "set-row" }, [UI.h("label", { class: "set-label", text: "角色" }), picker]));
      box.appendChild(UI.h("div", { class: "set-row" }, [
        UI.h("label", { class: "set-label", text: "检索" }), search,
        UI.h("button", { class: "btn btn-sm", type: "button", text: "检索", onclick: function () { refresh(); } }),
      ]));
      box.appendChild(UI.h("div", { class: "sub",
        text: "归属主体取「对谁」选择的人；更正 / 归档带 revision，冲突时刷新重试。" }));
      memHost = UI.h("div", { class: "mem-list" });
      box.appendChild(memHost);
      holder.appendChild(box);

      var create = UI.h("div", { class: "card panel" }, [UI.h("h3", { text: "记一条人物事实" })]);
      var text = UI.h("textarea", { class: "set-input", rows: 3, style: "width:100%;resize:vertical;",
        placeholder: "越短越好：生日、喜好、工作、身体……", oninput: function () { memDirty = true; } });
      create.appendChild(UI.h("div", { class: "set-row" }, [UI.h("label", { class: "set-label", text: "内容" }), text]));
      create.appendChild(UI.h("div", { class: "row-actions" }, [UI.h("button", {
        class: "btn btn-sm btn-primary", type: "button", text: "记住",
        onclick: async function () {
          try {
            await ctx.apiPost("companionMemoryCreate", {
              character_id: memCharacter, subject_id: ctx.who(),
              text: text.value, source: "manual",
            });
            ctx.toast("已记下");
            memDirty = false;
            await refresh();
          } catch (error) { ctx.toast(String((error && error.message) || error), true); }
        },
      })]));
      holder.appendChild(create);
    }

    async function loadMemories() {
      if (!memHost) return;
      UI.clear(memHost);
      memHost.appendChild(UI.h("div", { class: "sub", text: "正在读取…" }));
      try {
        var data = await ctx.apiGet("companionMemories", {
          character_id: memCharacter, subject_id: ctx.who(), q: memQuery, limit: 50,
        });
        UI.clear(memHost);
        var items = data.memories || [];
        if (!items.length) memHost.appendChild(UI.empty("（这段归属下还没有记忆）"));
        items.forEach(function (item) { memHost.appendChild(memoryRow(item)); });
      } catch (error) {
        UI.clear(memHost);
        memHost.appendChild(UI.errorBox(String((error && error.message) || error)));
      }
    }

    /* ---- 名单区（聊天许可 / 亲密对象）---- */

    function idList(text) {
      return String(text || "").split(/[\s,，、;；]+/).map(function (item) { return item.trim(); })
        .filter(function (item) { return item.length > 0; });
    }

    function renderAccess() {
      var data = access || {};
      var mode = data.chat_roster_mode || "unconfigured";
      var box = UI.h("div", { class: "card panel" }, [UI.h("h3", { text: "聊天许可名单" })]);
      box.appendChild(UI.h("div", { class: "sub",
        text: "未配置＝不限制（任何人都能跟她说话）；白名单＝只有名单里的主体能聊，空名单＝谁都不许聊。"
          + "QQ 与设备走同一份判定，设备凭据不能替名单外的人拿到聊天权。" }));
      var modeBox = UI.h("select", { class: "set-input", "aria-label": "聊天许可模式" }, [
        UI.h("option", { value: "unconfigured", text: "未配置（不限制）" }),
        UI.h("option", { value: "allow_list", text: "白名单（只有名单内可以聊）" }),
      ]);
      modeBox.value = mode;
      modeBox.addEventListener("change", function () { accessDirty = true; });
      var roster = UI.h("textarea", { class: "set-input", rows: 4,
        style: "width:100%;resize:vertical;", placeholder: "每行一个主体 id（QQ 号）",
        oninput: function () { accessDirty = true; } },
        (data.chat_roster || []).join("\n"));
      box.appendChild(UI.h("div", { class: "set-row" }, [UI.h("label", { class: "set-label", text: "模式" }), modeBox]));
      box.appendChild(UI.h("div", { class: "set-row" }, [UI.h("label", { class: "set-label", text: "名单" }), roster]));
      box.appendChild(UI.h("div", { class: "row-actions" }, [
        UI.h("button", { class: "btn btn-sm btn-primary", type: "button", text: "保存名单",
          onclick: async function () {
            try {
              var result = await ctx.apiPost("companionAccessSave", {
                chat_roster_mode: modeBox.value,
                chat_roster: idList(roster.value),
                intimate: idList(intimate.value),
              });
              // 服务端说没存上就是没存上：**不谎报成功**
              if (result && result.ok === false) {
                throw new Error(String(result.error || "名单保存未成功，请刷新后重试。"));
              }
              ctx.toast("名单已保存，QQ 与设备立即按新名单判定");
              accessDirty = false;
              await refresh();
            } catch (error) {
              ctx.toast(String((error && error.message) || error), true);
            }
          } }),
      ]));
      holder.appendChild(box);

      var intimateBox = UI.h("div", { class: "card panel" }, [UI.h("h3", { text: "亲密对象名单" })]);
      intimateBox.appendChild(UI.h("div", { class: "sub",
        text: "＝设置里的「最亲密名单」（同一份）：恋爱日记可见范围、设备配对资格、"
          + "主动消息与「主人」判定都读它；不推导聊天许可，名单外的人只是不能配对、看不到恋爱日记。" }));
      var intimate = UI.h("textarea", { class: "set-input", rows: 4,
        style: "width:100%;resize:vertical;", placeholder: "每行一个主体 id（QQ 号）",
        oninput: function () { accessDirty = true; } },
        (data.intimate || []).join("\n"));
      intimateBox.appendChild(UI.h("div", { class: "set-row" }, [UI.h("label", { class: "set-label", text: "名单" }), intimate]));
      holder.appendChild(intimateBox);
    }

    async function loadAccess() {
      try {
        access = await ctx.apiGet("companionAccess", {});
      } catch (error) {
        access = null;
      }
    }

    function render() {
      if (!holder) return;
      UI.clear(holder);
      if (kernel && kernel.state !== "ready") {
        holder.appendChild(UI.h("div", { class: "card panel" }, [
          UI.h("h3", { text: "陪伴内核未就绪" }),
          UI.h("div", { class: "sub", text: kernel.reason || "内核不可用，角色与记忆管理暂不可用。" }),
          UI.h("div", { class: "sub",
            text: "请在「设置」里开启陪伴聊天内核并确认插件版本携带内核模块；未就绪时聊天会被明确拒绝，这里不会出现假的可用状态。" }),
        ]));
        return;
      }
      holder.appendChild(UI.h("div", { class: "subtabs", role: "tablist", "aria-label": "角色与记忆" }, [
        UI.h("button", { class: "subtab" + (section === "roles" ? " active" : ""), type: "button", role: "tab",
          "aria-selected": section === "roles" ? "true" : "false", text: "角色",
          onclick: function () { section = "roles"; render(); } }),
        UI.h("button", { class: "subtab" + (section === "memories" ? " active" : ""), type: "button", role: "tab",
          "aria-selected": section === "memories" ? "true" : "false", text: "记忆",
          onclick: function () { section = "memories"; render(); refresh(); } }),
        UI.h("button", { class: "subtab" + (section === "access" ? " active" : ""), type: "button", role: "tab",
          "aria-selected": section === "access" ? "true" : "false", text: "名单",
          onclick: function () { section = "access"; render(); refresh(); } }),
      ]));
      if (section === "roles") renderRoles();
      else if (section === "access") renderAccess();
      else renderMemories();
    }

    async function refresh() {
      if (!holder) return;
      try {
        var data = await ctx.apiGet("companionRoles", {});
        kernel = data.kernel || kernel;
        roles = data.roles || [];
        defaultCharacterId = String(data.default_character_id || "");
        if (selectedId && !roles.some(function (item) { return item.character_id === selectedId; })) {
          selectedId = "";  /* 编辑目标被删除：表单回「新建」态，而不是对着旧 revision 保存 */
        }
        dirty = false;
        render();
        if (section === "memories") await loadMemories();
        if (section === "access") { await loadAccess(); render(); }
      } catch (error) {
        UI.clear(holder);
        holder.appendChild(UI.errorBox(String((error && error.message) || error)));
      }
    }

    return {
      mount: function (target) { holder = target; },
      refresh: refresh,
      unmount: function () { holder = null; memHost = null; roles = []; kernel = null; dirty = false; memDirty = false; access = null; accessDirty = false; defaultCharacterId = ""; },
      hasUnsavedChanges: function () { return dirty || memDirty || accessDirty; },
    };
  };
})(window);
