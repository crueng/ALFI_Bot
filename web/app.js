"use strict";

const $ = id => document.getElementById(id);
const input = $("message");
const mobile = window.matchMedia("(max-width: 820px)");
const isMac = /Mac|iPhone|iPad/.test(navigator.platform);
const modifier = isMac ? "⌘" : "Strg";
$("modKey").textContent = modifier;
let current = "", active = null, server = null, channelMap = new Map(), names = new Map();
let busy = false, loading = false, online = false, signature = "";
const drafts = new Map(), folded = new Set();

function make(tag, cls, text) {
  const item = document.createElement(tag);
  if (cls) item.className = cls;
  if (text !== undefined) item.textContent = text;
  return item;
}

function icon(name, cls = "") {
  const el = document.createElementNS("http://www.w3.org/2000/svg","svg");
  el.setAttribute("class","icon " + cls);
  el.setAttribute("aria-hidden","true");
  const use = document.createElementNS(el.namespaceURI,"use");
  use.setAttribute("href","#i-"+name);
  el.append(use);
  return el;
}

function avatar(el, url, name) {
  const initials = Array.from(name.trim())[0]?.toUpperCase() || "?";
  el.textContent = initials;
  if (!url || !url.startsWith("https://cdn.discordapp.com/")) return;
  const image = new Image();
  image.alt = "";
  image.onerror = () => { if (el.contains(image)) el.textContent = initials; };
  image.src = url;
  el.replaceChildren(image);
}

function showRail(open) {
  $("rail").classList.toggle("open", open);
  $("shade").hidden = !open;
  $("menu").setAttribute("aria-expanded", String(open));
  document.querySelector("main").inert = open;
  if (!open && mobile.matches) $("menu").focus({preventScroll:true});
}

$("menu").onclick = () => showRail(true);
$("dismiss").onclick = $("shade").onclick = () => showRail(false);
mobile.addEventListener("change", () => showRail(false));
$("query").oninput = drawChannels;
$("refresh").onclick = () => refresh(true);

function drawChannels() {
  const container = $("channels"), savedScroll = container.scrollTop;
  const filter = $("query").value.trim().toLocaleLowerCase("de").replace(/^#/,"");
  const list = document.createDocumentFragment();
  for (const group of server?.groups ?? []) {
    const rows = group.channels.filter(row => [row.name, group.name, row.parent || ""].some(
      text => text.toLocaleLowerCase("de").includes(filter)
    ));
    if (!rows.length) continue;
    const section = make("section","group");
    const toggle = make("button");
    toggle.append(icon("down"),make("span","",group.name));
    toggle.setAttribute("aria-expanded", String(Boolean(filter) || !folded.has(group.id)));
    toggle.onclick = () => {
      const wasOpen = toggle.getAttribute("aria-expanded") === "true";
      toggle.setAttribute("aria-expanded", String(!wasOpen));
      if (wasOpen) folded.add(group.id); else folded.delete(group.id);
    };
    const entries = make("div");
    for (const ch of rows) {
      const button = make("button","row " + ch.kind);
      button.dataset.id = ch.id;
      button.title = ch.name + (ch.reason ? " · " + ch.reason : "");
      button.setAttribute("aria-current",String(ch.id === current));
      button.append(icon(ch.kind), make("span","", ch.name));
      if (ch.reason) {
        button.append(icon("lock","lock"));
        button.setAttribute("aria-label",ch.name+" · Nur lesen");
      }
      button.onclick = () => choose(ch.id, true);
      entries.append(button);
    }
    section.append(toggle, entries);
    list.append(section);
  }
  if (!list.childElementCount) list.append(make("p","no-matches",filter ? "Keine passenden Kanäle." : "Keine sichtbaren Kanäle."));
  container.replaceChildren(list);
  if (!filter) container.scrollTop = savedScroll;
}

function saveDraft() {
  if (!current) return;
  if (input.value || $("subject").value || $("tag").value) {
    drafts.set(current, {text: input.value, title: $("subject").value, tag: $("tag").value});
  } else drafts.delete(current);
}

function choose(id, clicked = false) {
  if (busy) return;
  const changed = current !== id;
  saveDraft();
  current = id;
  active = channelMap.get(id);
  const channel = active?.channel;
  const draft = drafts.get(id);
  if (changed) {
    input.value = draft?.text ?? "";
    $("subject").value = draft?.title ?? "";
    $("feedback").hidden = true;
  }
  const forum = channel && ["forum","media"].includes(channel.kind);
  $("forum").hidden = !forum;
  $("pageTitle").textContent = forum ? "Beitrag verfassen" : "Nachricht verfassen";
  $("send").querySelector("span").textContent = forum ? "Veröffentlichen" : "Senden";
  $("subject").required = Boolean(forum);
  $("tag").required = Boolean(forum && channel.tagRequired);
  $("tag").hidden = !channel?.tags?.length;
  $("tag").replaceChildren(new Option(channel?.tagRequired ? "Tag auswählen" : "Ohne Tag",""));
  for (const tag of channel?.tags ?? []) $("tag").add(new Option(tag.name,tag.id));
  $("tag").value = draft?.tag || "";
  if ($("tag").selectedIndex < 0) $("tag").selectedIndex = 0;
  $("groupName").textContent = channel?.parent || active?.group || "";
  $("divider").hidden = !channel;
  $("currentType").querySelector("use").setAttribute("href","#i-"+(channel?.kind ?? "text"));
  $("current").textContent = channel?.name || "Kanal auswählen";
  $("openChannel").hidden = !channel;
  if (channel) $("openChannel").href = "https://discord.com/channels/"+server.guild.id+"/"+channel.id;
  input.placeholder = channel?.reason ? "Dieser Kanal ist schreibgeschützt." :
    channel ? "Nachricht an " + (["voice","stage"].includes(channel.kind) ? "" : "#") + channel.name + " …" :
      "Wähle zuerst einen Kanal aus …";
  for (const b of document.querySelectorAll(".row")) b.setAttribute("aria-current",String(b.dataset.id === id));
  update();
  if (clicked) {
    showRail(false);
    if (!mobile.matches && !input.disabled) (forum && !$("subject").value ? $("subject") : input).focus();
  }
}

function update() {
  const channel = active?.channel;
  const disabled = busy || !online || !channel || Boolean(channel.reason);
  const length = input.value.length;
  const validText = input.value.trim() && length <= 2000;
  const forumOk = $("forum").hidden || ($("subject").value.trim() && (!$("tag").required || $("tag").value));
  $("send").disabled = disabled || !validText || !forumOk;
  input.readOnly = busy;
  input.disabled = disabled && !busy;
  $("subject").disabled = $("tag").disabled = disabled;
  for (const el of $("tools").querySelectorAll("button")) el.disabled = disabled;
  $("counter").textContent = length.toLocaleString("de-DE")+" / 2.000";
  $("counter").classList.toggle("full", length >= 1900);
  $("postTitle").hidden = $("forum").hidden || !$("subject").value;
  $("postTitle").textContent = $("subject").value;
  if (online) {
    $("notice").textContent = channel?.reason || (!channel ? "Wähle einen Kanal aus der Liste aus." : "");
    $("notice").hidden = !$("notice").textContent;
  }
  $("render").classList.toggle("empty",!validText);
  if (validText) renderMarkdown($("render"), input.value, names);
  else $("render").textContent = "Hier erscheint deine formatierte Nachricht.";
  updateClock();
}

function updateClock() {
  $("clock").textContent = "Heute um "+new Date().toLocaleTimeString("de-DE",{hour:"2-digit",minute:"2-digit"});
}

function onEdit() {
  $("feedback").hidden = true;
  saveDraft();
  update();
}

input.oninput = $("subject").oninput = $("tag").onchange = onEdit;
$("subject").onkeydown = event => {
  if (event.key === "Enter" && !event.isComposing) { event.preventDefault(); input.focus(); }
};

function feedback(text, ok, url = "") {
  const box = $("feedback");
  box.classList.toggle("error",!ok);
  box.replaceChildren();
  if (ok) box.append(icon("check"));
  box.append(make("span","",text));
  if (url.startsWith("https://discord.com/channels/")) {
    const a = make("a","","In Discord ansehen ↗");
    a.href = url; a.target="_blank"; a.rel="noopener noreferrer"; box.append(a);
  }
  box.hidden = false;
}

async function refresh(force = false) {
  if (loading || busy) return;
  loading = true;
  if (force) $("refresh").classList.add("loading");
  try {
    const response = await fetch("/api/channels",{cache:"no-store"});
    const data = await response.json();
    if (busy) return;
    if (!response.ok) throw new Error(data.error);
    online = true;
    document.body.classList.add("online");
    $("status").textContent = "Online";
    const next = JSON.stringify(data);
    if (signature !== next) {
      signature = next; server = data;
      document.title = data.bot.name + " · " + data.guild.name;
      $("serverName").textContent = $("serverName").title = data.guild.name;
      if (data.guild.icon) avatar($("serverLogo"),data.guild.icon,data.guild.name);
      $("botName").textContent = $("previewName").textContent = data.bot.name;
      for (const id of ["myAvatar","previewAvatar"]) avatar($(id),data.bot.avatar,data.bot.name);
      const previouslySelected = current;
      channelMap.clear(); names.clear();
      for (const group of data.groups) for (const channel of group.channels) {
        channelMap.set(channel.id,{group:group.name,channel});
        names.set(channel.id,channel.name);
      }
      const all = [...channelMap.values()].map(entry=>entry.channel);
      const first = all.find(c=>!c.reason && ["text","news"].includes(c.kind)) || all.find(c=>!c.reason) || all[0];
      // Nie den Text eines verschwundenen Kanals an ein anderes Ziel übernehmen.
      const id = previouslySelected ? (channelMap.has(current) ? current : "") : (first?.id || "");
      choose(id);
      for (const key of drafts.keys()) if (!channelMap.has(key)) drafts.delete(key);
      drawChannels();
    } else if (!$("notice").hidden || input.disabled) update();
  } catch (error) {
    if (busy) return;
    online = false;
    document.body.classList.remove("online");
    $("status").textContent = "Getrennt";
    $("notice").textContent = error.message?.startsWith("Der Bot") ? error.message :
      "Verbindung zum Bot unterbrochen. Die Seite versucht es automatisch erneut.";
    $("notice").hidden = false;
    update();
  } finally {
    loading=false;
    $("refresh").classList.remove("loading");
  }
}

$("composer").onsubmit = async event => {
  event.preventDefault();
  if (busy || $("send").disabled || !active) return;
  const target = active.channel;
  const payload = {content:input.value};
  if (!$("forum").hidden) {payload.title=$("subject").value; payload.tag=$("tag").value;}
  busy = true;
  $("channels").inert = true;
  $("feedback").hidden = true;
  const label = $("send").querySelector("span");
  const original = label.textContent;
  label.textContent="Sende …";
  update();
  try {
    const response = await fetch("/api/channels/"+target.id+"/messages",{
      method:"POST", headers:{"Content-Type":"application/json","X-ALFI-Request":"compose"},
      body:JSON.stringify(payload)
    });
    const data = await response.json();
    if (response.ok) {
      drafts.delete(target.id); input.value = ""; $("subject").value = ""; $("tag").value = "";
      feedback("In "+target.name+" gesendet.",true,data.url);
    } else feedback(data.error || "Die Nachricht konnte nicht gesendet werden.",false);
  } catch {
    feedback("Versand unbestätigt. Prüfe vor dem erneuten Senden den Discord-Kanal.",false);
  } finally {
    busy = false; $("channels").inert = false; label.textContent=original;
    update();
    if (!mobile.matches) input.focus();
    if (payload.title) refresh();
  }
};

const formats = [
  ["bold","Fett","**","b","B"],["italic","Kursiv","*","i","I"],
  ["under","Unterstrichen","__","u","U"],["strike","Durchgestrichen","~~","s","S"],
  null,["heading","Überschrift","# "],["list","Aufzählung","- "],["numbers","Nummerierte Liste","1. "],["quote","Zitat","> "],
  null,["link","Link einfügen",""],["code","Inline-Code","`"],["block","Codeblock","```"],
  ["spoiler","Spoiler","||"]
];

function replaceSelection(text, start, end, selectStart, selectEnd) {
  if (input.value.length + text.length - (end-start) > 2000) {
    feedback("Für diese Formatierung fehlen Zeichen. Die Grenze liegt bei 2.000.",false); return;
  }
  input.focus();
  input.setRangeText(text,start,end,"end");
  input.setSelectionRange(start+selectStart,start+selectEnd);
  onEdit();
}

function format(kind) {
  if (input.disabled || busy) return;
  const marker = formats.find(f=>f?.[0]===kind)[2];
  let a = input.selectionStart, b = input.selectionEnd;
  const value = input.value;
  const selected = value.slice(a,b);
  if (kind === "link") {
    $("linkLabel").value = selected;
    $("linkUrl").value = "";
    $("linkDialog").showModal();
    (selected ? $("linkUrl") : $("linkLabel")).focus();
    return;
  }
  if (["heading","quote","list","numbers"].includes(kind)) {
    const lineStart = value.slice(0,a).lastIndexOf("\n")+1;
    const portion = value.slice(lineStart,b);
    const lines = portion.split("\n");
    const prefix = index => kind === "numbers" ? (index+1)+". " : marker;
    const undo = lines.every((line,index)=>line.startsWith(prefix(index)));
    const text = lines.map((line,index)=>undo ? line.slice(prefix(index).length) : prefix(index)+line).join("\n");
    replaceSelection(text,lineStart,b,a===b ? text.length : 0,text.length);
    return;
  }
  let left = marker, right = marker;
  if (kind === "block") {
    left = (a && value[a-1] !== "\n" ? "\n" : "")+marker+"\n";
    right = "\n"+marker+(b < value.length && value[b] !== "\n" ? "\n" : "");
  }
  // Ein einzelnes Sternchen nur entfernen, wenn Kursiv tatsächlich aktiv ist.
  function paired(before, after) {
    if (!before.endsWith(left) || !after.startsWith(right)) return false;
    if (kind !== "italic") return true;
    const prefix = before.match(/\*+$/)[0].length;
    const suffix = after.match(/^\*+/)[0].length;
    return Math.min(prefix, suffix) % 2 === 1;
  }
  if (paired(value.slice(0,a), value.slice(b))) {
    replaceSelection(selected,a-left.length,b+right.length,0,selected.length);
  } else if (selected.length >= left.length+right.length && paired(selected,selected)) {
    const plain = selected.slice(left.length,-right.length);
    replaceSelection(plain,a,b,0,plain.length);
  } else {
    replaceSelection(left+selected+right,a,b,left.length,left.length+selected.length);
  }
}

for (const spec of formats) {
  if (!spec) { $("tools").append(make("span","sep")); continue; }
  const [id,label,mark,tag,letter] = spec;
  const btn = make("button"); btn.type="button"; btn.disabled = true;
  btn.append(tag ? make(tag,"",letter) : icon(id));
  btn.setAttribute("aria-label",label);
  btn.title = label+(["bold","italic","under","link"].includes(id) ? " ("+modifier+" + "+(letter || "K")+")" : "");
  btn.onmousedown = e => e.preventDefault();
  btn.onclick = () => format(id);
  $("tools").append(btn);
}

$("linkForm").onsubmit = event => {
  event.preventDefault();
  const url = $("linkUrl").value;
  const label = $("linkLabel").value.trim();
  if (!label || !/^https?:\/\/\S+$/i.test(url)) return;
  const markup = "["+label.replaceAll("]","\\]")+"]("+url.replaceAll(")","%29")+")";
  $("linkDialog").close();
  replaceSelection(markup,input.selectionStart,input.selectionEnd,markup.length,markup.length);
};

for (const btn of document.querySelectorAll("[data-close]")) btn.onclick=()=>btn.closest("dialog").close();
for (const [label,syntax] of [
  ["Fett","**Text**"],["Kursiv","*Text*"],["Unterstrichen","__Text__"],["Durchgestrichen","~~Text~~"],
  ["Spoiler","||Text||"],["Überschriften","#  /  ##  /  ###"],["Kleiner Text","-# Text"],
  ["Listen","- Text  /  1. Text"],["Zitate","> Text  /  >>> Text"],["Link","[Text](https://…)"],
  ["Inline-Code","`Text`"],["Codeblock","```Code```"]
]) {
  const dd = make("dd"); dd.append(make("code","",syntax));
  $("syntax").append(make("dt","",label),dd);
}
$("help").onclick = ()=>$("guide").showModal();
input.addEventListener("keydown", event=>{
  if (!(event.metaKey || event.ctrlKey) || event.isComposing || event.altKey || busy) return;
  if (event.key === "Enter") {
    event.preventDefault();
    if (!event.repeat && !$("send").disabled) $("composer").requestSubmit();
    return;
  }
  const style = {b:"bold",i:"italic",u:"under",k:"link"}[event.key.toLowerCase()];
  if (style) { event.preventDefault(); format(style); }
});
document.addEventListener("keydown", event=>{
  if (document.querySelector("dialog[open]")) return;
  if (event.key === "Escape") {
    if ($("query").value && event.target === $("query")) { $("query").value=""; drawChannels(); }
    else if ($("rail").classList.contains("open")) showRail(false);
  }
  if (event.key === "/" && !event.target.matches("textarea,input,select")) {
    event.preventDefault();
    if (mobile.matches) showRail(true);
    $("query").focus();
  }
});
refresh();
setInterval(()=>{ if(!document.hidden) refresh(); },15000);
document.addEventListener("visibilitychange",()=>{ if(!document.hidden) refresh(); });
