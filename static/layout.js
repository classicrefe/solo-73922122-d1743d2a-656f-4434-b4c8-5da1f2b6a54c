/* 排样区渲染与轮询。
 * 只重绘 #layout-panel 内部，不触碰页面上的表单，
 * 因此求解期间未提交的编辑内容会被完整保留。 */
(function () {
  "use strict";

  const panel = document.getElementById("layout-panel");
  if (!panel) return;

  const stateUrl = panel.dataset.stateUrl;
  const solveUrl = panel.dataset.solveUrl;
  const pollMs = parseInt(panel.dataset.pollMs || "1500", 10);

  function esc(value) {
    return String(value).replace(/[&<>"']/g, function (ch) {
      return {
        "&": "&amp;", "<": "&lt;", ">": "&gt;",
        '"': "&quot;", "'": "&#39;",
      }[ch];
    });
  }

  const STATUS_TEXT = { queued: "排队中", running: "计算中" };

  function groupHoles(holes) {
    const out = [];
    for (const [pos, pitch] of holes) {
      if (out.length && out[out.length - 1][0] === pos) {
        out[out.length - 1][1].push(pitch);
      } else {
        out.push([pos, [pitch]]);
      }
    }
    return out;
  }

  function assignmentsTable(detail) {
    const rows = detail.assignments.map(function (a) {
      const shift = a.shift > 0 ? "+" + a.shift : String(a.shift);
      return "<tr><td>" + a.seq + "</td><td>" +
        a.notes.map(esc).join(" ") + "</td><td>" +
        esc(a.orig) + "</td><td>" + esc(a.new) + "</td><td>" +
        esc(shift) + "</td></tr>";
    }).join("");
    return '<table><tr><th>组</th><th>音符</th><th>原拍格</th><th>新拍格</th>' +
      "<th>挪动</th></tr>" + rows + "</table>";
  }

  function feasibleBlock(sol) {
    const d = sol.detail;
    let html = '<p class="ok-banner">✔ 排样生效（对应版本 v' +
      esc(sol.tune_version) + "）</p>";
    html += "<p>总挪动格数（各组挪动之和，已取最小）：<strong class=\"big\">" +
      esc(sol.total_shift) + "</strong></p>";
    html += assignmentsTable(d);

    const grouped = groupHoles(d.holes_to_punch);
    html += "<h3>还要打的孔（" + d.holes_to_punch.length + " 个）</h3>";
    if (grouped.length) {
      html += '<ul class="hole-list">' + grouped.map(function (g) {
        return "<li>第 " + esc(g[0]) + " 格：" +
          g[1].map(esc).join("、") + "</li>";
      }).join("") + "</ul>";
    } else {
      html += '<p class="ok-text">全部孔都已打好，无需再打孔。</p>';
    }
    if (d.reused && d.reused.length) {
      html += "<h3>沿用的已打孔（" + d.reused.length + " 个）</h3><p>" +
        d.reused.map(function (h) {
          return "第 " + esc(h[0]) + " 格 " + esc(h[1]);
        }).join("；") + "</p>";
    }
    return html;
  }

  function infeasibleBlock(sol) {
    return '<div class="infeasible">✖ 无解（对应版本 v' +
      esc(sol.tune_version) + "）：" + esc(sol.message) + "</div>";
  }

  function staleBlock(state) {
    const stale = state.stale;
    let html = '<details class="old-solution" open>' +
      "<summary>旧排样（版本 v" + esc(stale.tune_version) +
      "，已失效，勿照此打孔；点击折叠）</summary>";
    html += stale.feasible
      ? assignmentsTable(stale.detail)
      : "<p>旧版本无解：" + esc(stale.message) + "</p>";
    if (state.stale_old_feasible) {
      html += "<p class=\"hint\">更早的可行排样（同样已失效）：</p>" +
        assignmentsTable(state.stale_old_feasible.detail);
    }
    html += "</details>";
    return html;
  }

  function render(state) {
    let html = "<h2>排样区 <span class=\"version-tag\">曲目版本 v" +
      esc(state.version) + "</span></h2>";

    const waiting = state.job_status === "queued" ||
      state.job_status === "running";

    if (waiting) {
      // 等待时收起旧待打孔：只显示状态，不给可照做的孔位清单
      html += '<p class="waiting"><span class="spinner" aria-hidden="true"></span>' +
        STATUS_TEXT[state.job_status] + "（目标版本 v" +
        esc(state.target_version) + "）……保存请求无需等待，可继续改谱或记孔。</p>";
      if (state.attempts > 1) {
        html += '<p class="warn">第 ' + esc(state.attempts) +
          " 次尝试（上次失败：" + esc(state.last_error || "未知错误") + "）</p>";
      }
      if (state.stale) {
        html += '<p class="hint">重排进行中，下方旧排样已收起，待新版本结论生效后再打孔。</p>';
        html += staleBlock(state);
      } else if (!state.latest) {
        html += '<p class="hint">尚无生效排样，首个排样完成后会自动显示在这里。</p>';
      }
    } else if (state.latest) {
      html += state.latest.feasible
        ? feasibleBlock(state.latest)
        : infeasibleBlock(state.latest);
      if (!state.latest.feasible && state.stale_old_feasible) {
        html += '<details class="old-solution">' +
          "<summary>旧排样（已失效，勿照此打孔；点击展开）</summary>" +
          assignmentsTable(state.stale_old_feasible.detail) + "</details>";
      }
      if (!state.latest.feasible) {
        html += '<p class="hint">打孔记录已保留。可修改曲谱、调整参数或删除误记的孔，' +
          "保存后会自动在后台重新排样。</p>";
      }
    } else if (state.stale) {
      html += '<p class="warn">⚠ 当前版本还没有排样结论。</p>';
      html += staleBlock(state);
    } else {
      html += '<p class="hint">尚未重排。保存曲谱或补记打孔后会自动在后台排样。</p>';
    }

    html += '<form method="post" action="' + solveUrl + '" class="inline-form ' +
      "solve-form\">" +
      '<button type="submit" class="solve-btn"' +
      (waiting ? " disabled" : "") + ">" +
      (waiting ? "重排进行中…" : "立即重排") + "</button>" +
      '<span class="hint">同版本重复点击会合为一次；排队 / 计算中连续保存只补算最新版本。</span>' +
      "</form>";

    panel.innerHTML = html;

    const form = panel.querySelector(".solve-form");
    if (form) {
      form.addEventListener("submit", function (ev) {
        ev.preventDefault();
        const btn = form.querySelector(".solve-btn");
        btn.disabled = true;
        fetch(solveUrl, {
          method: "POST",
          headers: { Accept: "application/json" },
        }).then(function (r) { return r.json(); })
          .then(function () { poll(); })
          .catch(function () { btn.disabled = false; });
      });
    }
  }

  function poll() {
    fetch(stateUrl, { headers: { Accept: "application/json" } })
      .then(function (r) {
        if (!r.ok) throw new Error("state " + r.status);
        return r.json();
      })
      .then(render)
      .catch(function () { /* 网络抖动时保留当前画面，等下轮轮询 */ });
  }

  render(JSON.parse(panel.dataset.initial));
  setInterval(poll, pollMs);
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible") poll();
  });
})();
