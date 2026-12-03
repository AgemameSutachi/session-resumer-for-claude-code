// 復元画面の表示と入力の受け渡し（決まりは Python の resumer_webgui.py が持つ）。
// Python から受けた view を描き、操作を pywebview.api へ渡す。問い（確認の窓）は
// 答えを api.answer(id, choice) で返す（Esc・× は null）。
(function () {
  "use strict";

  var started = false;
  var view = null;
  var queue = []; // まだ出していない問い
  var current = null; // 出している問い
  // 描いた表示の通し番号（js_api は並んで走るので、古い戻りが後から届くことがある）
  var viewSeq = 0;
  var autoSeq = 0;
  // 前回描いたもの（同じなら作り直さない）
  var drawnRows = null;
  var drawnDetail = null;
  var drawnSelected;

  function $(id) { return document.getElementById(id); }

  function api() {
    if (window.pywebview && window.pywebview.api) return window.pywebview.api;
    return window.mockApi || null;
  }

  // Python を呼んで、戻りの表示と問いを反映する
  function call(name) {
    var a = api();
    if (!a || typeof a[name] !== "function") return Promise.resolve();
    var args = Array.prototype.slice.call(arguments, 1);
    return Promise.resolve(a[name].apply(a, args)).then(apply, function (e) {
      console.error(name, e);
      showFailure();
    });
  }

  // 画面の処理の失敗（次の全体の表示が来るまで残す）
  function showFailure() {
    var el = $("result");
    var log = view && view.log_path ? "：\n" + view.log_path : "。";
    el.textContent = "処理に失敗しました。ログを見てください" + log;
    el.className = "result ng";
    el.hidden = false;
  }

  // 問いを積む。Python は開いている問いを毎回まとめて送るので、id で重複を除く。
  // 新しい表示が持たない問い（取り消し済み）は、まだ出していなければ積みから外す
  var known = {}; // 積んだ・出した・答えた問いの id
  function enqueue(asks, fresh) {
    if (fresh) {
      var live = {};
      asks.forEach(function (q) { live[q.id] = true; });
      queue = queue.filter(function (q) { return live[q.id]; });
    }
    asks.forEach(function (q) {
      if (known[q.id]) return;
      known[q.id] = true;
      queue.push(q);
    });
    nextDialog();
  }

  function apply(res) {
    if (!res) return;
    if (res.error) {
      console.error(res.error);
      showFailure();
      return;
    }
    var seq = res.seq || 0;
    var fresh = !!res.view && (!seq || seq > viewSeq);
    // 問いは描く前に積む（描画で例外が出ても問いは出す。答えないと Python の数が戻らない）。
    // 古い表示の問いも捨てない
    if (res.asks) enqueue(res.asks, fresh);
    try {
      if (res.view) {
        if (fresh) {
          if (seq) viewSeq = seq;
          render(res.view, !seq || seq > autoSeq);
          if (seq > autoSeq) autoSeq = seq;
        }
      } else if ("auto" in res) {
        if (!seq || seq > autoSeq) {
          if (seq) autoSeq = seq;
          renderAuto(res.auto);
        }
      }
    } catch (e) {
      console.error("render", e);
      showFailure();
    }
  }
  // 裏（刻み・起動の終わり）から Python が押し出す口
  window.resumerPush = apply;

  // ---- 描く ----------------------------------------------------------------

  function setText(el, text, cls, base) {
    el.textContent = text || "";
    el.className = (base || "") + (cls ? " " + cls : "");
    el.hidden = !text;
  }

  // 自動の復元の帯だけを書き換える（秒が動いただけのとき）
  function renderAuto(auto) {
    var band = $("auto");
    if (auto) {
      band.hidden = false;
      band.classList.toggle("urgent", !!auto.urgent);
      $("auto-time").textContent = auto.time;
      $("auto-text").textContent = auto.text;
    } else {
      band.hidden = true;
    }
  }

  function renderRows(v) {
    var key = JSON.stringify(v.rows);
    if (key === drawnRows && v.selected === drawnSelected) return;
    var selChanged = v.selected !== drawnSelected;
    drawnRows = key;
    drawnSelected = v.selected;
    var frag = document.createDocumentFragment();
    var selTr = null;
    v.rows.forEach(function (row) {
      var tr = document.createElement("tr");
      tr.dataset.id = row.id;
      var cls = row.sep ? "sep" : row.cls || "";
      if (row.id === v.selected) {
        cls += " selected";
        selTr = tr;
      }
      tr.className = cls.trim();
      row.cells.forEach(function (text) {
        var td = document.createElement("td");
        td.textContent = text;
        td.title = text;
        tr.appendChild(td);
      });
      frag.appendChild(tr);
    });
    $("rows").replaceChildren(frag);
    // 送るのは選んだ行が変わったときだけ（自分で巻き戻した位置を毎回戻さない）
    if (selTr && selChanged) selTr.scrollIntoView({ block: "nearest" });
  }

  function renderDetail(v) {
    var key = v.detail_title + "\u0000" + JSON.stringify(v.detail);
    if (key === drawnDetail) return;
    drawnDetail = key;
    $("detail-title").textContent = v.detail_title;
    var dfrag = document.createDocumentFragment();
    v.detail.forEach(function (seg) {
      var span = document.createElement("span");
      span.textContent = seg[0];
      if (seg[1] && seg[1].length) span.className = seg[1].join(" ");
      dfrag.appendChild(span);
    });
    $("detail").replaceChildren(dfrag);
  }

  function render(v, withAuto) {
    var hadFocus = document.activeElement === $("list-wrap");
    view = v;
    document.title = v.title;
    document.body.classList.toggle("busy", !!v.busy);
    if (withAuto) renderAuto(v.auto);

    $("header").textContent = v.header;
    setText($("status"), v.status.text, v.status.cls, "status");
    $("subheader").textContent = v.subheader;
    $("subheader").hidden = !v.subheader;

    $("list-wrap").hidden = !v.has_rows;
    $("splitter").hidden = !v.has_rows;
    $("detail-box").hidden = !v.has_rows;
    $("empty").hidden = v.has_rows;
    $("empty").textContent = v.empty;
    renderRows(v);
    renderDetail(v);

    setText($("result"), v.result.text, v.result.cls, "result");

    var b = v.buttons;
    ["all-btn", "none-btn", "single-btn", "restore-btn"].forEach(function (id) {
      $(id).hidden = !b.ops;
    });
    $("all-btn").disabled = !b.all.enabled;
    $("none-btn").disabled = !b.none.enabled;
    $("reload-btn").disabled = !b.reload.enabled;
    $("single-btn").textContent = b.single.text;
    $("single-btn").title = b.single.text; // 幅で切れても全文が読めるように
    $("single-btn").disabled = !b.single.enabled;
    $("restore-btn").textContent = b.restore.text;
    $("restore-btn").disabled = !b.restore.enabled;
    $("start-btn").hidden = !b.start.shown;
    $("start-btn").disabled = !b.start.enabled;

    // 押したボタンが押せなくなる等でフォーカスが行き場を失ったら、一覧へ戻す
    var lost = document.activeElement === document.body || !document.activeElement;
    if (!current && (hadFocus || lost) && !$("list-wrap").hidden) {
      $("list-wrap").focus();
    }
  }

  // ---- 一覧の操作 ------------------------------------------------------------

  function rowOf(target) {
    var tr = target.closest ? target.closest("tr") : null;
    return tr && tr.dataset ? tr.dataset.id : null;
  }

  $("rows").addEventListener("click", function (e) {
    var id = rowOf(e.target);
    if (!id) return;
    var td = e.target.closest("td");
    var onCheck = !!td && td.cellIndex === 0;
    $("list-wrap").focus();
    // 1回目は click、2回目以降は double（tkinter の Button-1 と Double-1 に合わせる）
    if (e.detail >= 2) call("double", id, onCheck);
    else call("click", id, onCheck);
  });

  function pageRows() {
    return Math.max(1, Math.floor($("list-wrap").clientHeight / 26) - 1);
  }

  $("list-wrap").addEventListener("keydown", function (e) {
    if (current) return;
    // 動かす先は Python がいまの一覧で決める（手元の古い表示で決めない）
    var keys = {
      ArrowDown: function () { call("move", 1); },
      ArrowUp: function () { call("move", -1); },
      PageDown: function () { call("move", "page_down", pageRows()); },
      PageUp: function () { call("move", "page_up", pageRows()); },
      Home: function () { call("move", "home"); },
      End: function () { call("move", "end"); },
      " ": function () { if (!e.repeat) call("key", "space"); },
      Enter: function () { if (!e.repeat) call("key", "enter"); },
    };
    var fn = keys[e.key];
    if (fn) {
      e.preventDefault();
      e.stopPropagation();
      fn();
    }
  });

  document.addEventListener("keydown", function (e) {
    if (current) return;
    if (e.key === "Escape" && !e.repeat) {
      e.preventDefault();
      call("key", "escape"); // ログオン時の画面では Python が何もしない
    }
  });

  // 一覧と詳細の仕切り（ドラッグで一覧の高さを変える）
  (function () {
    var bar = $("splitter");
    var list = $("list-wrap");
    var detail = $("detail-box");
    var startY = 0;
    var startH = 0;
    bar.addEventListener("pointerdown", function (e) {
      startY = e.clientY;
      startH = list.getBoundingClientRect().height;
      bar.setPointerCapture(e.pointerId);
      e.preventDefault();
    });
    bar.addEventListener("pointermove", function (e) {
      if (!bar.hasPointerCapture(e.pointerId)) return;
      var total = list.getBoundingClientRect().height + detail.getBoundingClientRect().height;
      // 最小は CSS と同じ（一覧＝見出し＋2行 76px・詳細＝題＋2行 64px）
      var h = Math.max(76, Math.min(total - 64, startH + e.clientY - startY));
      // 高さそのものではなく比で持つ（窓を低くしたら両方が縮み、ボタン列に重ならない）
      list.style.flex = h + " 1 0";
      detail.style.flex = Math.max(1, total - h) + " 1 0";
    });
    bar.addEventListener("pointerup", function (e) {
      if (bar.hasPointerCapture(e.pointerId)) bar.releasePointerCapture(e.pointerId);
    });
  })();

  // ---- ボタン ----------------------------------------------------------------

  function bind(id, name) {
    $(id).addEventListener("click", function () { call(name); });
  }
  bind("auto-btn", "cancel_auto");
  bind("start-btn", "start_daemon");
  bind("all-btn", "select_last");
  bind("none-btn", "select_none");
  bind("reload-btn", "reload");
  bind("single-btn", "restore_selected");
  bind("restore-btn", "restore_checked");
  bind("close-btn", "close");

  // ---- 確認の窓 --------------------------------------------------------------

  var dlg = $("dlg");

  function nextDialog() {
    if (current || !queue.length) return;
    current = queue.shift();
    current.answered = false;
    dlg.dataset.qid = String(current.id);
    $("dlg-head").hidden = current.kind !== "error";
    $("dlg-text").textContent = current.text;
    dlg.className = "dlg" + (current.kind === "error" ? " error" : "");
    var box = $("dlg-buttons");
    box.replaceChildren();
    var q = current;
    q.buttons = q.choices.map(function (label, i) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.textContent = label;
      if (i === q.default) btn.className = "accent";
      btn.addEventListener("click", function () { finish(q.id, i); });
      box.appendChild(btn);
      return btn;
    });
    dlg.showModal();
    var def = q.buttons[q.default];
    if (def) def.focus();
  }

  // qid の問いに答える（いま出している問いでなければ何もしない）
  function finish(qid, choice) {
    var q = current;
    if (!q || q.id !== qid || q.answered) return;
    q.answered = true;
    current = null;
    if (dlg.open) dlg.close();
    // close() は開く前のフォーカスへ戻す。エラーの窓では、起動中に押した「閉じる」へ戻り、
    // 続く Enter で開き直さずに閉じてしまうので、一覧へ移す
    if (q.kind === "error" && !$("list-wrap").hidden) $("list-wrap").focus();
    call("answer", q.id, choice).then(nextDialog);
  }

  function shownId() {
    return Number(dlg.dataset.qid);
  }

  // 窓の外（後ろの暗い所）を押しても、フォーカスをボタンから外さない
  dlg.addEventListener("mousedown", function (e) {
    if (e.target === dlg) e.preventDefault();
  });
  dlg.addEventListener("keydown", function (e) {
    // 後ろの一覧へ漏らさない（漏れると Enter が復元になる）
    e.stopPropagation();
    if (!current) return;
    if (e.key === "Enter") {
      e.preventDefault();
      if (e.repeat) return; // 押しっぱなしで次の問いまで押さない
      var i = current.buttons.indexOf(document.activeElement);
      finish(current.id, i >= 0 ? i : current.default);
    } else if (e.key === "Escape") {
      e.preventDefault();
      finish(current.id, null);
    }
  });
  // Esc（cancel）・ほかの手段で閉じた（close）も取り消し。close は遅れて届くことが
  // あるので、出した問いの id と照らして、次に開いた問いを取り消さない
  dlg.addEventListener("cancel", function (e) {
    e.preventDefault();
    finish(shownId(), null);
  });
  dlg.addEventListener("close", function () {
    if (dlg.open) return; // すでに次の問いが開いている
    if (current && current.id === shownId() && !current.answered) {
      finish(current.id, null);
    }
  });

  // ---- 起動 ------------------------------------------------------------------

  function boot() {
    // pywebview が api の口を付け終える前（pywebviewready の前）なら、出来事を待つ
    var a = api();
    if (started || !a || typeof a.page_ready !== "function") return;
    started = true;
    call("page_ready").then(function () {
      if (!$("list-wrap").hidden) $("list-wrap").focus();
    });
  }

  window.addEventListener("pywebviewready", boot);
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
