// 見た目を確かめるための偽の api（index.html?mock のときだけ読む）。
// 本物の決まりは Python にある。ここは描き方と操作の受け渡しを見るための最小のもの。
(function () {
  "use strict";
  var rows = [
    { id: "a", last: true, name: "blog-draft", where: "画面（1）", checked: true, prompt: "下書きの見出しを直して…", cwd: "developing\\blog-draft" },
    { id: "b", last: true, name: "companion-app", where: "窓なし（1）・連携", checked: false, same: true, prompt: "再起動のあと…", cwd: "developing\\companion-app" },
    { id: "c", last: true, name: "研修資料", where: "画面（1）", checked: true, bad: "フォルダがありません", prompt: "資料の続き", cwd: "docs\\training" },
    { id: "d", last: false, name: "古い作業", where: "画面（1）", checked: false, prompt: "（依頼の記録なし）", cwd: "completed\\old" },
  ];
  var selected = "a";
  var showEnded = false;
  var result = { text: "", cls: "sub" };
  var autoLeft = 300;
  var autoOn = /auto/.test(location.search);
  var qid = 1;
  var asks = [];
  var chain = {}; // 答えると次の問いが続く問いの id
  var answers = []; // 受けた答え（[id, choice]）。次の問いが取り消されていないかを見る
  window.mockAnswers = answers;

  function mark(r) {
    if (r.bad) return "－";
    return r.checked ? "☑" : "☐";
  }

  function view() {
    var last = rows.filter(function (r) { return r.last; });
    var ended = rows.filter(function (r) { return !r.last; });
    var out = [];
    var on = last.filter(function (r) { return r.checked && !r.bad; }).length;
    var ok = last.filter(function (r) { return !r.bad; }).length;
    out.push({ id: "__sep_last", sep: true, cells: [on === ok ? "☑" : on ? "▣" : "☐", "前回の終了時に稼働", "", ok + " 件中 " + on + " 件 ☑", "", "← 左の印で一括付け外し（▣＝一部）", ""] });
    last.forEach(function (r) { out.push(cellsOf(r)); });
    out.push({ id: "__sep_ended", sep: true, cells: [showEnded ? "▼" : "▶", "以前に終了したもの", "", "", "", "過去 14 日・" + ended.length + " 件 ― クリックで" + (showEnded ? "隠す" : "表示"), ""] });
    if (showEnded) ended.forEach(function (r) { out.push(cellsOf(r)); });
    var n = rows.filter(function (r) { return r.checked && !r.bad; }).length;
    var sel = rows.filter(function (r) { return r.id === selected; })[0];
    return {
      title: "Claude セッション復元",
      startup: autoOn,
      busy: false,
      auto: autoOn ? { time: Math.floor(autoLeft / 60) + ":" + ("0" + (autoLeft % 60)).slice(-2), text: "後に「チェックした " + n + " 件を復元」を自動で押します。\n止めるときは右の「自動で復元しない」か、「閉じる」を押してください。", urgent: autoLeft <= 30 } : null,
      header: "前回の終了時（11/28 09:00 ごろ）に動いていたセッション：3 件（うち 1 件は復元できず、1 件は同じ名前のものが稼働中のためチェックを外しています）",
      status: { text: "● 記録中：いま 5 件が実行中（最終確認 11/28 09:40）。このまま再起動しても、この画面から戻せます。", cls: "ok" },
      subheader: "チェック（☑）したものを元の場所で開きます（左端のクリックかスペースで付け外し）。\n開く場所：画面（1）＝Windows Terminal のタブ／窓なし（1）・裏（0）＝画面を出さずに再開（claude.ai から操作）。数字は Windows のセッション番号です。\n赤字は開けない・開けなかったもの。理由は状態の列と下の欄に出ます（開けなかったものは、もう一度「復元」を押すと開き直します）。",
      has_rows: true,
      empty: "",
      rows: out,
      selected: selected,
      detail_title: sel ? "選択中の行：" + sel.name : (selected === "__sep_last" ? "前回の終了時に稼働" : "以前に終了したもの"),
      detail: sel ? [
        sel.bad ? ["復元できません：" + sel.bad + "\n\n", ["key", "warn"]] : ["", []],
        ["画面（1）：Windows Terminal のタブで開く ― 既定（settings の defaultMode） ― D:\\work\\" + sel.cwd + "\n", ["key"]],
        [sel.checked ? "☑ チェック済み（右下の「チェックした " + n + " 件を復元」で開きます）\n\n" : "☐ チェックなし（このままでは復元されません。左下のボタンで1件だけ開けます）\n\n", []],
        sel.same ? ["『" + sel.name + "』という名前のセッションがすでに動いています。同じ作業を二重に動かしていないか確かめてください（そのため最初はチェックを外してあります）。\n\n", ["note"]] : ["", []],
        ["最後の依頼：\n", ["key"]], [sel.prompt + "\n\n", []],
        ["最後の返答（結び）：\n", ["key"]], ["… 試しは通りました。次は本番の手前で止めています。\n\n", []],
        ["実行するコマンド：", ["key"]], ["claude --resume " + sel.id + " --name=" + sel.name + "\n", []],
      ] : [["左端の印をクリックするか、スペースキーで、前回分のチェックをまとめて付け外しできます。\n", []]],
      result: result,
      buttons: {
        restore: { text: n ? "チェックした " + n + " 件を復元" : "復元", enabled: n > 0 },
        single: sel && !sel.bad ? { text: "この行だけ開く" + (sel.same ? "（同じ名前が稼働中）" : ""), enabled: true } : { text: sel ? "「" + sel.name + "」は開けません" : "行を選ぶと1件だけ開けます", enabled: false },
        all: { enabled: true }, none: { enabled: n > 0 }, reload: { enabled: true },
        start: { enabled: true, shown: false }, close: { enabled: true }, ops: true,
      },
    };
  }

  function cellsOf(r) {
    return { id: r.id, sep: false, cls: r.bad ? "bad" : r.last ? "" : "ended", cells: [mark(r), r.name, r.where, r.bad || (r.same ? "同じ名前が稼働中" : ""), "11/28 09:3" + r.id.charCodeAt(0) % 10, r.prompt, r.cwd] };
  }

  function out() {
    var a = asks;
    asks = [];
    return { view: view(), asks: a };
  }

  function find(id) { return rows.filter(function (r) { return r.id === id; })[0]; }

  function toggle(id) {
    var r = find(id);
    if (r && !r.bad) r.checked = !r.checked;
  }

  window.mockApi = {
    page_ready: function () { return out(); },
    get_view: function () { return out(); },
    select: function (id) { selected = id; return out(); },
    move: function (step, page) {
      var ids = view().rows.map(function (r) { return r.id; });
      var i = ids.indexOf(selected);
      var j = step === "home" ? 0 : step === "end" ? ids.length - 1
        : Math.max(0, Math.min(ids.length - 1, i + (step === "page_down" ? page : step === "page_up" ? -page : step)));
      selected = ids[j];
      return out();
    },
    click: function (id, onCheck) {
      if (id === "__sep_ended") showEnded = !showEnded;
      else if (id === "__sep_last") {
        if (onCheck) rows.forEach(function (r) { if (r.last && !r.bad) r.checked = !rows.some(function (x) { return x.last && x.checked && !x.bad; }); });
        else selected = id;
      } else { selected = id; if (onCheck) toggle(id); }
      return out();
    },
    double: function (id, onCheck) { if (find(id) && onCheck) toggle(id); return out(); },
    key: function (name) {
      if (name === "space") toggle(selected);
      if (name === "enter") return this.restore_checked();
      return out();
    },
    select_last: function () {
      asks.push({ id: qid++, kind: "ask", title: "", text: "前回分のうち 1 件は、同じ名前のセッションがすでに動いています。\nそれらにもチェックを付けると、同じ作業が二重に動くことがあります。", choices: ["同じ名前のもの以外にチェック（おすすめ）", "同じ名前のものも含めてチェック", "やめる"], default: 0 });
      return out();
    },
    select_none: function () { rows.forEach(function (r) { r.checked = false; }); return out(); },
    reload: function () { return out(); },
    // 本物と同じく、同じ名前の3択に答えると件数の確認が続けて出る（続く問いの流れを見る）
    restore_checked: function () {
      var id = qid++;
      chain[id] = true;
      asks.push({ id: id, kind: "ask", title: "", text: "チェックしたうち 1 件は、この一覧を読み込んだあとで同じ名前のセッションが動き出しました（blog-draft）。", choices: ["同じ名前のもの以外の 29 件を開く（おすすめ）", "同じ名前のものも含めて開く", "やめる"], default: 0 });
      return out();
    },
    restore_selected: function () {
      asks.push({ id: qid++, kind: "error", title: "", text: "開けませんでした：想定外のエラーです。\n少し待って、もう一度押してください。", choices: ["OK"], default: 0 });
      return out();
    },
    start_daemon: function () { return out(); },
    cancel_auto: function () { autoOn = false; result = { text: "自動の復元を止めました。", cls: "sub" }; return out(); },
    close: function () { result = { text: "（偽の api: 閉じるが押されました）", cls: "sub" }; return out(); },
    answer: function (id, choice) {
      answers.push([id, choice]);
      result = { text: "（偽の api: 答え " + JSON.stringify(answers) + "）", cls: "note" };
      if (chain[id] && (choice === 0 || choice === 1)) {
        asks.push({ id: qid++, kind: "ask", title: "", text: "29 件を一度に開きます。PC が重くなることがあります。", choices: ["29 件を開く", "やめる"], default: 1 });
      }
      delete chain[id];
      return out();
    },
  };

  if (autoOn) {
    setInterval(function () {
      if (autoLeft > 0) autoLeft -= 1;
      if (window.resumerPush) window.resumerPush({ view: view(), asks: [] });
    }, 1000);
  }
})();
