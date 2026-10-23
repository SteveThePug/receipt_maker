// The receipt preview: a strip of thermal paper drawn from /api/preview's parts.

import {h, clear} from "./dom.js";

export function paper() {
  const strip = h("div", {class: "paper-strip"});
  const meta = h("div", {class: "paper-meta"});
  const root = h("div", {class: "paper-wrap"}, h("div", {class: "paper"}, strip), meta);
  return {
    root,
    show(preview) {
      clear(strip, preview.parts.map((part) => {
        if (part.image) return h("img", {src: part.image, alt: ""});
        const cls = ["t", `s${part.size || 1}`, part.bold ? "b" : "", part.center ? "c" : ""];
        return h("pre", {class: cls.join(" ")}, part.text);
      }));
      const length = `${preview.height_mm} mm of paper`;
      clear(meta,
        h("span", {class: preview.too_long ? "err" : "muted"},
          preview.too_long ? `${length}: over the ${preview.max_mm} mm limit` : length),
        (preview.warnings || []).map((w) => h("div", {class: "warn"}, w)));
      root.classList.remove("error");
    },
    error(text) {
      clear(strip, h("pre", {class: "t s1 placeholder"}, text));
      clear(meta);
      root.classList.add("error");
    },
    empty(text) {
      clear(strip, h("pre", {class: "t s1 placeholder"}, text));
      clear(meta);
      root.classList.remove("error");
    },
  };
}
