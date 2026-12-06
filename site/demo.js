/*
 * JumnuyBot six-step scripted demo.
 *
 * Every visible string comes from the i18n dictionaries exposed by site.js
 * (window.JB.t). The conversation is rebuilt whenever the language changes,
 * and autoplay pauses when the visitor takes control or asks for reduced
 * motion. No network calls, no storage, no real messages.
 */
(function () {
  "use strict";

  var STEP_MS = 3000;
  var APPROVE_MS = 900;
  var TOTAL = 6;

  var chat = document.getElementById("demo-chat");
  var chatStage = document.querySelector(".demo-stage");
  var progress = document.getElementById("demo-progress");
  var countEl = document.getElementById("demo-step-count");
  var titleEl = document.getElementById("demo-step-title");
  var captionEl = document.getElementById("demo-step-caption");
  var helpEl = document.getElementById("demo-help");
  var reducedEl = document.getElementById("demo-reduced");
  var nextBtn = document.getElementById("demo-next");
  var prevBtn = document.getElementById("demo-prev");
  var pauseBtn = document.getElementById("demo-pause");
  var replayBtn = document.getElementById("demo-replay");

  var state = {
    step: 0,
    playing: true,
    advanceTimer: 0,
    uiTimers: [],
    dots: []
  };

  var motionQuery = null;
  var reduceMotion = false;

  function t(key) {
    return window.JB ? window.JB.t(key) : "";
  }

  function isKhmer() {
    return window.JB && window.JB.lang() === "km";
  }

  function localizeNumber(value) {
    var text = String(value);
    if (!isKhmer()) return text;
    var khmerDigits = "០១២៣៤៥៦៧៨៩";
    return text.replace(/[0-9]/g, function (digit) {
      return khmerDigits.charAt(Number(digit));
    });
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function clearAdvance() {
    if (state.advanceTimer) {
      window.clearTimeout(state.advanceTimer);
      state.advanceTimer = 0;
    }
  }

  function clearUiTimers() {
    while (state.uiTimers.length) {
      window.clearTimeout(state.uiTimers.pop());
    }
  }

  function later(fn, delay) {
    state.uiTimers.push(window.setTimeout(fn, delay));
  }

  function baseBubble(options) {
    var bubble = el("div", "bubble" + (options.out ? " out" : ""));
    if (options.sender) {
      var sender = el("span", "sender");
      var avatar = el("span", "bot-avatar", "J");
      avatar.setAttribute("aria-hidden", "true");
      sender.appendChild(avatar);
      sender.appendChild(document.createTextNode(options.sender));
      bubble.appendChild(sender);
    }
    if (options.text) {
      bubble.appendChild(el("span", null, options.text));
    }
    (options.children || []).forEach(function (child) {
      bubble.appendChild(child);
    });
    if (options.meta) {
      bubble.appendChild(el("span", "meta", options.meta));
    }
    return bubble;
  }

  function systemBubble(text) {
    var bubble = el("div", "bubble system");
    bubble.appendChild(el("span", null, text));
    return bubble;
  }

  function adminCard() {
    var card = el("div", "admin-card");
    card.appendChild(el("span", "admin-label", t("demo.step2.admin_label")));
    card.appendChild(el("span", null, t("demo.step2.tap")));
    var approve = el("span", "approve-btn", t("demo.step2.approve"));
    card.appendChild(approve);
    card.setAttribute("data-approve", "1");
    // The button is a visual affordance inside a simulated chat; the real
    // approve action lives in Telegram, so keep it out of the tab order.
    approve.setAttribute("aria-hidden", "true");
    return card;
  }

  function conflictedBubble(meta) {
    var children = [];
    children.push(el("span", "conflict-badge", t("demo.step4.badge")));
    children.push(el("span", null, t("demo.step4.a")));

    var list = el("ul", "recap-list");
    list.appendChild(el("li", null, t("demo.step4.one")));
    list.appendChild(el("li", null, t("demo.step4.two")));
    children.push(list);

    var note = el("div", "uncertainty", t("demo.step4.note"));
    children.push(note);

    return baseBubble({
      sender: "JumnuyBot",
      children: children,
      meta: meta
    });
  }

  function triageCard(meta) {
    var card = el("div", "triage");
    var top = el("div", "triage-top");
    top.appendChild(el("span", "triage-label", t("demo.step5.card_label")));
    top.appendChild(el("span", "priority-chip", t("demo.step5.priority")));
    card.appendChild(top);

    card.appendChild(el("h4", null, t("demo.step5.task")));
    card.appendChild(el("div", "due", t("demo.step5.deadline")));
    card.appendChild(el("div", "reason", t("demo.step5.reason")));

    var call = el("div", "call-anim");
    var icon = el("span", "phone-icon", "☎");
    icon.setAttribute("aria-hidden", "true");
    call.appendChild(icon);

    var callText = el("span");
    callText.appendChild(el("span", null, t("demo.step5.call")));
    callText.appendChild(el("span", "call-note", t("demo.step5.call_note")));
    call.appendChild(callText);
    card.appendChild(call);

    card.appendChild(el("span", "meta", meta));
    return card;
  }

  function recapBubble(meta) {
    var children = [];
    children.push(el("span", null, t("demo.step6.a")));

    var list = el("ul", "recap-list");
    list.appendChild(el("li", null, t("demo.step6.t1")));
    list.appendChild(el("li", null, t("demo.step6.t2")));
    list.appendChild(el("li", null, t("demo.step6.t3")));
    children.push(list);
    children.push(el("div", "next-deadline", t("demo.step6.next")));

    return baseBubble({
      sender: "JumnuyBot",
      children: children,
      meta: meta
    });
  }

  function endCard() {
    var card = el("div", "end-card");
    card.appendChild(el("h3", null, t("demo.step6.end_title")));
    card.appendChild(el("p", null, t("demo.step6.end_body")));

    var row = el("div", "btn-row center");
    var tryLink = el("a", "btn btn-telegram btn-sm", t("demo.try"));
    tryLink.setAttribute("data-tg-link", "startgroup");
    row.appendChild(tryLink);

    var guide = el("a", "btn btn-secondary btn-sm", t("demo.guide"));
    guide.href = "docs.html";
    row.appendChild(guide);

    card.appendChild(row);
    return card;
  }

  function citeChild() {
    var cite = el("span", "cite");
    cite.appendChild(el("span", null, t("demo.step3.source") + ": " + t("demo.step3.sender")));
    cite.appendChild(document.createTextNode(" · "));

    var link = el("a", "link-chip", t("demo.step3.link"));
    link.setAttribute("data-tg-link", "plain");
    cite.appendChild(link);
    return cite;
  }

  function messagesForStep(index) {
    var nodes = [];

    if (index === 0) {
      nodes.push(systemBubble(t("demo.step1.system")));
      nodes.push(baseBubble({
        sender: "JumnuyBot",
        text: t("demo.step1.bot"),
        meta: t("demo.time.1")
      }));
      nodes.push(baseBubble({
        out: true,
        text: t("demo.step1.member"),
        meta: t("demo.time.2")
      }));
    }

    if (index === 1) {
      nodes.push(baseBubble({
        out: true,
        text: t("demo.step2.student"),
        meta: t("demo.time.3")
      }));
      nodes.push(baseBubble({
        sender: "JumnuyBot",
        text: t("demo.step2.refuse"),
        meta: t("demo.time.3")
      }));
      nodes.push(adminCard());
      nodes.push(baseBubble({
        sender: "JumnuyBot",
        text: t("demo.step2.approved"),
        meta: t("demo.time.3")
      }));
    }

    if (index === 2) {
      nodes.push(baseBubble({
        out: true,
        text: t("demo.step3.q"),
        meta: t("demo.time.4")
      }));
      nodes.push(baseBubble({
        sender: "JumnuyBot",
        text: t("demo.step3.a"),
        children: [citeChild()],
        meta: t("demo.time.4")
      }));
    }

    if (index === 3) {
      nodes.push(baseBubble({
        out: true,
        text: t("demo.step4.q"),
        meta: t("demo.time.5")
      }));
      nodes.push(conflictedBubble(t("demo.time.5")));
    }

    if (index === 4) {
      nodes.push(baseBubble({
        out: true,
        text: t("demo.step5.q"),
        meta: t("demo.time.6")
      }));
      nodes.push(triageCard(t("demo.time.6")));
    }

    if (index === 5) {
      nodes.push(baseBubble({
        out: true,
        text: t("demo.step6.q"),
        meta: t("demo.time.6")
      }));
      nodes.push(recapBubble(t("demo.time.6")));
      nodes.push(endCard());
    }

    return nodes;
  }

  function updateCaption() {
    var n = state.step + 1;
    var formatted = localizeNumber(n);
    countEl.textContent = window.JB
      ? window.JB.format("demo.step", { n: formatted })
      : "";
    titleEl.textContent = t("demo.step" + n + ".title");
    captionEl.textContent = t("demo.caption" + n);
  }

  function updateDots() {
    state.dots.forEach(function (dot, index) {
      if (index === state.step) {
        dot.setAttribute("aria-current", "step");
      } else {
        dot.removeAttribute("aria-current");
      }
      dot.classList.toggle("done", index < state.step);
      dot.setAttribute(
        "aria-label",
        window.JB ? window.JB.format("demo.goto", { n: localizeNumber(index + 1) }) : ""
      );
      dot.textContent = localizeNumber(index + 1);
    });
  }

  function updateButtons() {
    nextBtn.disabled = state.step >= TOTAL - 1;
    prevBtn.disabled = state.step === 0;
    pauseBtn.textContent = state.playing ? t("demo.pause") : t("demo.play");
    pauseBtn.setAttribute("aria-pressed", state.playing ? "false" : "true");
    pauseBtn.disabled = reduceMotion;
    document.body.classList.toggle("demo-paused", !state.playing);
  }

  function scrollToBottom() {
    if (!chat) return;
    // Wait for layout so scrollHeight includes the bubbles just appended.
    var pin = function () {
      chat.scrollTop = chat.scrollHeight;
    };
    pin();
    window.requestAnimationFrame(pin);
  }

  function scheduleAdvance() {
    clearAdvance();
    if (!state.playing || reduceMotion) return;
    if (state.step >= TOTAL - 1) {
      state.playing = false;
      updateButtons();
      return;
    }
    state.advanceTimer = window.setTimeout(function () {
      state.advanceTimer = 0;
      goTo(state.step + 1, true);
    }, STEP_MS);
  }

  function render() {
    if (!chat) return;
    clearUiTimers();
    chat.setAttribute("aria-live", "off");

    var fragment = document.createDocumentFragment();
    var index;
    for (index = 0; index <= state.step; index += 1) {
      messagesForStep(index).forEach(function (node) {
        fragment.appendChild(node);
      });
    }
    chat.textContent = "";
    chat.appendChild(fragment);
    chat.setAttribute("aria-live", "polite");

    var approve = chat.querySelector("[data-approve] .approve-btn");
    if (approve) {
      later(function () {
        approve.classList.add("pressed");
      }, APPROVE_MS);
    }

    updateCaption();
    updateDots();
    updateButtons();
    scrollToBottom();
    if (window.JB && window.JB.applyTgLinks) window.JB.applyTgLinks(chat);
  }

  function goTo(index, fromAutoplay) {
    var next = Math.max(0, Math.min(TOTAL - 1, index));
    var changed = next !== state.step;
    state.step = next;

    if (!fromAutoplay) {
      state.playing = false;
    }

    if (changed || !fromAutoplay) {
      render();
    } else {
      updateCaption();
      updateDots();
      updateButtons();
    }

    scheduleAdvance();
  }

  function replay() {
    state.step = 0;
    state.playing = !reduceMotion;
    render();
    scheduleAdvance();
  }

  function togglePlay() {
    if (reduceMotion) return;
    state.playing = !state.playing;
    if (state.playing && state.step >= TOTAL - 1) {
      state.step = 0;
      render();
    }
    updateButtons();
    scheduleAdvance();
  }

  function buildDots() {
    if (!progress) return;
    state.dots.forEach(function (dot) {
      dot.remove();
    });
    state.dots = [];

    var index;
    for (index = 0; index < TOTAL; index += 1) {
      var dot = document.createElement("button");
      dot.type = "button";
      dot.className = "dot";
      dot.addEventListener("click", function (event) {
        goTo(Number(event.currentTarget.getAttribute("data-step")), false);
      });
      dot.setAttribute("data-step", String(index));
      progress.appendChild(dot);
      state.dots.push(dot);
    }
  }

  function setReduceMotion(matches) {
    reduceMotion = matches;
    if (matches) {
      state.playing = false;
      clearAdvance();
    }
    if (helpEl) helpEl.classList.toggle("is-hidden", matches);
    if (reducedEl) reducedEl.classList.toggle("is-hidden", !matches);
    updateButtons();
  }

  function onLanguageChange() {
    buildDots();
    render();
    if (state.playing) scheduleAdvance();
  }

  function bind() {
    nextBtn.addEventListener("click", function () {
      goTo(state.step + 1, false);
    });
    prevBtn.addEventListener("click", function () {
      goTo(state.step - 1, false);
    });
    pauseBtn.addEventListener("click", togglePlay);
    replayBtn.addEventListener("click", replay);

    if (chatStage) {
      chatStage.addEventListener("keydown", function (event) {
        if (event.key === "ArrowRight") {
          event.preventDefault();
          goTo(state.step + 1, false);
        } else if (event.key === "ArrowLeft") {
          event.preventDefault();
          goTo(state.step - 1, false);
        }
      });
    }
  }

  function init() {
    if (!chat || !progress || !countEl || !titleEl || !captionEl) return;

    if (window.matchMedia) {
      motionQuery = window.matchMedia("(prefers-reduced-motion: reduce)");
      setReduceMotion(motionQuery.matches);
      var onChange = function (event) {
        setReduceMotion(event.matches);
        if (!event.matches) {
          state.playing = true;
          scheduleAdvance();
        }
      };
      if (motionQuery.addEventListener) {
        motionQuery.addEventListener("change", onChange);
      } else if (motionQuery.addListener) {
        motionQuery.addListener(onChange);
      }
    } else {
      setReduceMotion(false);
    }

    buildDots();
    bind();
    if (window.JB) window.JB.onLanguage(onLanguageChange);
    state.step = 0;
    state.playing = !reduceMotion;
    render();
    scheduleAdvance();
  }

  function boot() {
    if (!window.JB) {
      init();
      return;
    }
    if (window.JB.ready && typeof window.JB.ready.then === "function") {
      window.JB.ready.then(init, init);
    } else {
      init();
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();