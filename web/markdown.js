"use strict";

// Vorschau aus DOM-Knoten aufbauen. Der Originaltext wird weder verändert noch als HTML interpretiert.
function renderMarkdown(root, source, channelNames) {
  function node(tag, cls, value) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (value !== undefined) n.textContent = value;
    return n;
  }
  function link(label, href) {
    try {
      const url = new URL(href);
      if (!["http:", "https:"].includes(url.protocol)) return null;
      const a = node("a", "inline-link", label);
      a.href = url.href;
      a.title = url.href;
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      return a;
    } catch { return null; }
  }
  function spoiler() {
    const s = node("span", "spoiler");
    s.tabIndex = 0;
    s.setAttribute("role", "button");
    s.setAttribute("aria-label", "Spoiler aufdecken");
    s.setAttribute("aria-expanded", "false");
    function toggle() {
      const on = s.classList.toggle("shown");
      s.setAttribute("aria-expanded", String(on));
      s.setAttribute("aria-label", on ? "Spoiler verbergen" : "Spoiler aufdecken");
    }
    s.addEventListener("click", e => {
      if (!s.classList.contains("shown")) e.preventDefault();
      if (e.target.tagName !== "A") toggle();
    });
    s.addEventListener("keydown", e => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggle(); }
    });
    return s;
  }
  const styles = [["***","strong"],["**","strong"],["__","u"],["~~","s"],["||","spoiler"],["*","em"],["_","em"]];
  function inline(parent, str, depth = 0) {
    if (depth > 10) { parent.append(str); return; }
    let i = 0, pending = "";
    function add(el, length) {
      if (pending) parent.append(pending);
      pending = "";
      parent.append(el);
      i += length;
    }
    while (i < str.length) {
      const rest = str.slice(i);
      if (rest[0] === "\\" && rest.length > 1 && /[\\*_~|`#>\[\]()\-]/.test(rest[1])) {
        pending += rest[1]; i += 2; continue;
      }
      if (rest[0] === "`") {
        const fence = rest.startsWith("``") ? "``" : "`";
        const end = rest.indexOf(fence, fence.length);
        if (end > fence.length) {
          add(node("code", "", rest.slice(fence.length, end)), end + fence.length); continue;
        }
      }
      const masked = rest[0] === "[" && rest.match(/^\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/i);
      if (masked) {
        const target = link(masked[1], masked[2]);
        if (target) { add(target, masked[0].length); continue; }
      }
      const raw = rest.match(/^<?https?:\/\/[^\s<>]+/i);
      if (raw) {
        const url = raw[0].replace(/^</,"").replace(/[.!?,;]+$/, "");
        const length = rest.startsWith("<" + url + ">") ? url.length+2 : url.length;
        const a = link(url,url);
        if (a) { add(a,length); continue; }
      }
      const channel = rest.match(/^<#([0-9]+)>/);
      if (channel && channelNames.has(channel[1])) {
        add(node("span","mention","#"+channelNames.get(channel[1])), channel[0].length); continue;
      }
      let matched = false;
      for (const [marker, tag] of styles) {
        if (!rest.startsWith(marker) || (marker === "_" && i && /\w/.test(str[i-1]))) continue;
        let end = rest.indexOf(marker,marker.length);
        while (end > 0 && rest[end-1] === "\\") end = rest.indexOf(marker,end+1);
        if (end <= marker.length) continue;
        if (marker === "**" && rest[end+2] === "*" && rest.slice(2,end).includes("*")) end++;
        const el = tag === "spoiler" ? spoiler() : node(tag);
        const inside = marker === "***" ? el.appendChild(node("em")) : el;
        inline(inside,rest.slice(marker.length,end),depth+1);
        add(el,end+marker.length); matched = true; break;
      }
      if (!matched) pending += str[i++];
    }
    if (pending) parent.append(pending);
  }
  root.replaceChildren();
  const lines = source.split("\n");
  const fragment = document.createDocumentFragment();
  for (let i=0; i<lines.length; i++) {
    const line = lines[i];
    if (/^```/.test(line)) {
      const tail = line.slice(3);
      if (tail.endsWith("```")) {
        fragment.append(node("pre","",tail.slice(0,-3))); continue;
      }
      const block = /^[\w.+#-]*$/.test(tail) ? [] : [tail];
      while (i+1<lines.length && !/^```\s*$/.test(lines[i+1])) block.push(lines[++i]);
      i++;
      fragment.append(node("pre","",block.join("\n"))); continue;
    }
    const heading = line.match(/^(#{1,3}|-#)\s+(.+)$/);
    const list = line.match(/^([ \t]*)(?:([-*])|(\d+\.))\s+(.+)$/);
    let box = node("div");
    let text = line;
    if (heading) {
      if (heading[1] === "-#") box = node("small");
      else box.className = "h" + heading[1].length;
      text = heading[2];
    } else if (line.startsWith(">>> ")) {
      box.className = "quote";
      text = [line.slice(4),...lines.slice(i+1)].join("\n");
      i = lines.length;
    } else if (line.startsWith("> ")) {
      box.className = "quote";
      text = line.slice(2);
      while (lines[i+1]?.startsWith("> ")) text += "\n"+lines[++i].slice(2);
    } else if (list) {
      box.className = "list";
      box.append(node("span","",list[1]+(list[3] || "•")));
      inline(box.appendChild(node("span")),list[4]);
      fragment.append(box); continue;
    }
    if (text) inline(box,text);
    else box.append(node("br"));
    fragment.append(box);
  }
  root.append(fragment);
}
