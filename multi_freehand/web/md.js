// Text into markup, for the page of `freehand web`: the model's Markdown and language-aware code.
// Everything is escaped first and only then given the few tags below, so nothing the model (or a file) writes becomes
// markup of its own; web links are http(s), and local links are shown as their text in this viewer.
(function (global) {
"use strict";

const ENTITIES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ENTITIES[c]);

const GLYPHS = {
  copy: "M9 9h10v10H9zM5 15V5h10", wrap: "M4 6h16M4 11h12a4 4 0 0 1 0 8h-4m3-3-3 3 3 3M4 16h3",
};
function glyph(name, cls = "i") {
  return `<svg class="${cls}" viewBox="0 0 24 24" aria-hidden="true"><path d="${GLYPHS[name]}"></path></svg>`;
}
function webLink(href, text) {
  return `<a class="web-link" href="${href}" target="_blank" rel="noopener noreferrer" title="${href}">${text}</a>`;
}

// ---- code -----------------------------------------------------------------------------------------------------------
// Language-specific lexical rules, not a shared bag of keywords: prose in TeX must remain prose.
const CODE_ALIASES = {
  py: "python", python3: "python", js: "javascript", node: "javascript", nodejs: "javascript", jsx: "javascript",
  ts: "typescript", tsx: "typescript", sh: "bash", shell: "bash", zsh: "bash", yml: "yaml", tex: "latex",
  bib: "bibtex", rb: "ruby", rs: "rust", golang: "go", cxx: "cpp", "c++": "cpp", cc: "cpp", h: "c",
  cs: "csharp", "c#": "csharp", kt: "kotlin", html: "markup", xml: "markup", svg: "markup",
  scss: "css", makefile: "make", docker: "dockerfile", conf: "ini", rscript: "r",
};
const CODE_WORDS = {
  python: "and as assert async await break class continue def del elif else except finally for from global if import "
    + "in is lambda nonlocal not or pass raise return try while with yield True False None",
  javascript: "async await break case catch class const continue debugger default delete do else export extends "
    + "finally for from function get if import in instanceof let new of return set static super switch this throw "
    + "try typeof var void while with yield true false null undefined",
  typescript: "abstract any as asserts boolean constructor declare enum implements infer interface is keyof module "
    + "namespace never number override private protected public readonly require satisfies string symbol type "
    + "unknown using",
  bash: "if then else elif fi for while until do done in case esac function select time coproc declare local export "
    + "readonly return break continue source alias unalias unset set shift trap eval exec",
  c: "auto break case char const continue default do double else enum extern float for goto if inline int long "
    + "register restrict return short signed sizeof static struct switch typedef union unsigned void volatile while",
  cpp: "alignas alignof and asm bool catch class concept constexpr consteval constinit decltype delete explicit "
    + "export false friend mutable namespace new noexcept not nullptr operator or private protected public requires "
    + "static_assert template this thread_local throw true try typename using virtual wchar_t",
  java: "abstract assert boolean break byte case catch char class const continue default do double else enum extends "
    + "final finally float for if implements import instanceof int interface long native new package private protected "
    + "public record return sealed short static strictfp super switch synchronized this throw throws transient try "
    + "var void volatile while true false null",
  csharp: "abstract as async await base bool break byte case catch char checked class const continue decimal default "
    + "delegate do double else enum event explicit extern false finally fixed float for foreach get if implicit in int "
    + "interface internal is lock long namespace new null object operator out override params private protected public "
    + "readonly record ref return sbyte sealed set short sizeof stackalloc static string struct switch this throw true "
    + "try typeof uint ulong unchecked unsafe ushort using var virtual void volatile while yield",
  go: "break case chan const continue default defer else fallthrough for func go goto if import interface map package "
    + "range return select struct switch type var true false nil iota",
  rust: "as async await break const continue crate dyn else enum extern false fn for if impl in let loop match "
    + "mod move "
    + "mut pub ref return self Self static struct super trait true type unsafe use where while",
  ruby: "alias and begin break case class def defined do else elsif end ensure false for if in module next nil not or "
    + "redo rescue retry return self super then true undef unless until when while yield",
  swift: "actor any as associatedtype async await break case catch class continue default defer deinit do else enum "
    + "extension fallthrough false fileprivate for func guard if import in init inout internal is let nil open "
    + "operator "
    + "private protocol public repeat rethrows return self some static struct subscript super switch throw throws true "
    + "try typealias var where while",
  kotlin: "abstract actual annotation as break by catch class companion const constructor continue crossinline data "
    + "delegate do dynamic else enum expect external false field final finally for fun get if import in infix init "
    + "inline inner interface internal is lateinit noinline null object open operator out override package private "
    + "protected public reified return sealed set super suspend tailrec this throw true try typealias val var "
    + "when while",
  sql: "select from where join inner left right outer full cross on as and or not null is in exists between like ilike "
    + "union all distinct group by order having limit offset asc desc insert into values update set delete "
    + "create alter "
    + "drop table index view primary foreign key references constraint default case when then else end with recursive "
    + "over partition returning true false begin commit rollback explain",
  lua: "and break do else elseif end false for function goto if in local nil not or repeat return then true "
    + "until while",
  r: "if else repeat while function for in next break TRUE FALSE NULL NA NaN Inf",
  php: "abstract and array as break callable case catch class clone const continue declare default die do echo else "
    + "elseif empty endfor endforeach endif endwhile eval exit extends final finally fn for foreach function global "
    + "goto if implements include instanceof interface isset list namespace new null or print private protected public "
    + "require return static switch throw trait true false try unset use var while xor yield",
  dockerfile: "FROM RUN CMD LABEL MAINTAINER EXPOSE ENV ADD COPY ENTRYPOINT VOLUME USER WORKDIR ARG ONBUILD STOPSIGNAL "
    + "HEALTHCHECK SHELL",
  make: "include ifdef ifndef ifeq ifneq else endif define endef export unexport override private vpath",
  css: "", json: "true false null", yaml: "true false null yes no on off", toml: "true false", ini: "true false",
};
CODE_WORDS.typescript += " " + CODE_WORDS.javascript;
CODE_WORDS.cpp += " " + CODE_WORDS.c;
CODE_WORDS.jsonc = CODE_WORDS.json;
const CODE_SETS = Object.fromEntries(Object.entries(CODE_WORDS).map(([k, v]) => [k, new Set(v.split(" "))]));
const CODE_RULES = new Map();
const tint = (kind, text) => kind ? `<span class="t-${kind}">${esc(text)}</span>` : esc(text);

function codeRules(lang) {
  if (CODE_RULES.has(lang)) return CODE_RULES.get(lang);
  const rules = [];
  const add = (kind, re) => rules.push([kind, new RegExp(re.source, re.flags + "y")]);
  const string = /"(?:\\[\s\S]|[^"\\\n])*(?:"|$)|'(?:\\[\s\S]|[^'\\\n])*(?:'|$)/;
  const blockComment = /\/\*[\s\S]*?(?:\*\/|$)/;
  const commentHash = new Set(["python", "bash", "ruby", "r", "yaml", "toml", "ini", "make", "dockerfile"]);
  if (lang === "latex") {
    add("c", /%[^\n]*/);
    add((m) => tint("k", m[1]) + tint("p", "{") + tint("a", m[2]) + tint("p", "}"),
      /(\\(?:label|ref|eqref|pageref|autoref|cite[a-zA-Z]*|begin|end))\{([^{}\n]*)\}/);
    add("k", /\\(?:[A-Za-z@]+\*?|[^\n])/);
    add("p", /\$\$?|[{}\[\]_^&~]/);
    add("", /[^\\%${}\[\]_^&~]+/);
  } else if (lang === "bibtex") {
    add("c", /%[^\n]*/);
    add("k", /@[A-Za-z]+/);
    add("a", /[\w-]+(?=\s*=)/);
    add("s", string);
    add("p", /[{}=,]/);
  } else if (lang === "markup") {
    add("c", /<!--[\s\S]*?(?:-->|$)/);
    add("k", /<!DOCTYPE[^>]*>|<\/?[\w:.-]+/i);
    add("a", /[\w:.-]+(?=\s*=)/);
    add("s", string);
    add("n", /&(?:#\d+|#x[\da-f]+|[a-z]+);/i);
    add("p", /\/?>/);
    add("", /[^<&>"'\s]+/);
  } else {
    if (commentHash.has(lang)) add("c", /#[^\n]*/);
    else if (lang === "sql") add("c", /--[^\n]*|\/\*[\s\S]*?(?:\*\/|$)/);
    else if (lang === "lua") add("c", /--\[\[[\s\S]*?(?:\]\]|$)|--[^\n]*/);
    else if (lang !== "json" && lang !== "css") add("c", /\/\/[^\n]*|\/\*[\s\S]*?(?:\*\/|$)/);
    if (lang === "css") add("c", blockComment);
    if (lang === "python") {
      add("s", /(?:[rubf]{1,2})?(?:"""[\s\S]*?(?:"""|$)|'''[\s\S]*?(?:'''|$))/i);
      add("s", /[rubf]{1,2}(?:"(?:\\.|[^"\\\n])*(?:"|$)|'(?:\\.|[^'\\\n])*(?:'|$))/i);
      add("a", /@[\w.]+/);
    }
    if (["javascript", "typescript", "bash", "go"].includes(lang)) add("s", /`(?:\\[\s\S]|[^`\\])*(?:`|$)/);
    if (lang === "toml") add("s", /"""[\s\S]*?(?:"""|$)|'''[\s\S]*?(?:'''|$)/);
    if (lang === "lua") add("s", /\[\[[\s\S]*?(?:\]\]|$)/);
    if (lang === "rust") add("s", /r(#+)?"[\s\S]*?"\1/);
    if (["bash", "php", "make"].includes(lang)) add("a", /\$(?:\{[^}\n]*\}|\([^)\n]*\)|[\w@#?$*!-]+)/);
    if (["c", "cpp"].includes(lang)) add("k", /#[ \t]*[a-z]+/);
    if (lang === "json" || lang === "jsonc") add("a", /"(?:\\.|[^"\\])*"(?=\s*:)/);
    if (["yaml", "toml", "ini"].includes(lang)) {
      add("a", /[\w.-]+(?=\s*[:=])/);
      if (lang === "yaml") add("a", /[&*!][\w.-]+/);
      else add("a", /\[[^\]\n]+\]/);
    }
    if (lang === "css") {
      add("a", /--[\w-]+|[\w-]+(?=\s*:)/);
      add("n", /#[\da-f]{3,8}\b/i);
      add("k", /@[\w-]+|!important\b/);
      add("f", /[.#][a-z_][\w-]*/i);
    }
    add("s", lang === "sql" ? /'(?:''|[^'])*(?:'|$)|"(?:""|[^"])*(?:"|$)/ : string);
  }
  if (lang !== "latex" && lang !== "markup") {
    add("n", /\b(?:0[xX][\da-fA-F_]+|0[bB][01_]+|0[oO][0-7_]+|\d[\d_]*(?:\.\d[\d_]*)?(?:[eE][+-]?\d+)?)\b/);
    add((m, at, code) => {
      const word = m[0], key = ["sql", "yaml"].includes(lang) ? word.toLowerCase() : word;
      if (CODE_SETS[lang]?.has(key)) return tint("k", word);
      if (["json", "jsonc", "yaml", "toml", "ini", "bibtex"].includes(lang)) return esc(word);
      if (/^\s*\(/.test(code.slice(at + word.length))) return tint("f", word);
      if (/^[A-Z][A-Za-z\d]*[a-z][A-Za-z\d]*$/.test(word)) return tint("t", word);
      return esc(word);
    }, /[A-Za-z_$][\w$]*/);
  }
  CODE_RULES.set(lang, rules);
  return rules;
}

function highlight(code, lang) {
  lang = String(lang || "").toLowerCase();
  lang = Object.hasOwn(CODE_ALIASES, lang) ? CODE_ALIASES[lang] : lang;
  if (code.length > 60000 || !(Object.hasOwn(CODE_WORDS, lang) || ["latex", "bibtex", "markup"].includes(lang))) {
    return esc(code);
  }
  const rules = codeRules(lang), out = [];
  for (let at = 0; at < code.length;) {
    let found = false;
    for (const [kind, re] of rules) {
      re.lastIndex = at;
      const m = re.exec(code);
      if (!m) continue;
      out.push(typeof kind === "function" ? kind(m, at, code) : tint(kind, m[0]));
      at += m[0].length;
      found = true;
      break;
    }
    if (!found) out.push(esc(code[at++]));
  }
  return out.join("");
}

function codeBlock(code, lang) {
  return `<div class="code"><div class="code-bar"><span>${esc(lang || "")}</span>`
    + `<span class="code-tools"><button type="button" data-wrap title="Wrap lines" aria-label="Wrap lines"`
    + ` aria-pressed="false">${glyph("wrap")}</button><button type="button" data-copy title="Copy code"`
    + ` aria-label="Copy code">${glyph("copy")}</button></span></div>`
    + `<pre><code>${highlight(code, lang)}</code></pre></div>`;
}

// ---- math -----------------------------------------------------------------------------------------------------------
const SYMBOLS = {
  alpha: "α", beta: "β", gamma: "γ", delta: "δ", epsilon: "ϵ", varepsilon: "ε", zeta: "ζ", eta: "η", theta: "θ",
  vartheta: "ϑ", iota: "ι", kappa: "κ", lambda: "λ", mu: "μ", nu: "ν", xi: "ξ", pi: "π", varpi: "ϖ", rho: "ρ",
  varrho: "ϱ", sigma: "σ", varsigma: "ς", tau: "τ", upsilon: "υ", phi: "ϕ", varphi: "φ", chi: "χ", psi: "ψ",
  omega: "ω", Gamma: "Γ", Delta: "Δ", Theta: "Θ", Lambda: "Λ", Xi: "Ξ", Pi: "Π", Sigma: "Σ", Upsilon: "Υ",
  Phi: "Φ", Psi: "Ψ", Omega: "Ω",
  cdot: "·", times: "×", div: "÷", pm: "±", mp: "∓", le: "≤", leq: "≤", ge: "≥", geq: "≥", neq: "≠", ne: "≠",
  approx: "≈", equiv: "≡", sim: "∼", simeq: "≃", cong: "≅", propto: "∝", ll: "≪", gg: "≫", infty: "∞",
  to: "→", rightarrow: "→", leftarrow: "←", gets: "←", Rightarrow: "⇒", Leftarrow: "⇐", implies: "⇒",
  iff: "⇔", Leftrightarrow: "⇔", leftrightarrow: "↔", mapsto: "↦", uparrow: "↑", downarrow: "↓",
  in: "∈", notin: "∉", ni: "∋", subset: "⊂", supset: "⊃", subseteq: "⊆", supseteq: "⊇", cup: "∪", cap: "∩",
  setminus: "∖", emptyset: "∅", varnothing: "∅", forall: "∀", exists: "∃", neg: "¬", lnot: "¬", land: "∧",
  wedge: "∧", lor: "∨", vee: "∨", oplus: "⊕", otimes: "⊗", circ: "∘", bullet: "•", star: "⋆", ast: "∗",
  partial: "∂", nabla: "∇", sum: "∑", prod: "∏", coprod: "∐", int: "∫", iint: "∬", oint: "∮", sqrt: "√",
  ldots: "…", cdots: "⋯", vdots: "⋮", ddots: "⋱", dots: "…", prime: "′", degree: "°", angle: "∠",
  perp: "⊥", parallel: "∥", mid: "∣", vert: "|", Vert: "‖", langle: "⟨", rangle: "⟩", lfloor: "⌊",
  rfloor: "⌋", lceil: "⌈", rceil: "⌉", hbar: "ℏ", ell: "ℓ", Re: "ℜ", Im: "ℑ", aleph: "ℵ", top: "⊤", bot: "⊥",
  vdash: "⊢", models: "⊨", therefore: "∴", because: "∵", lbrace: "{", rbrace: "}", "{": "{", "}": "}",
  "|": "‖", "%": "%", "$": "$", "&": "&", "#": "#", _: "_", ",": " ", ";": " ", ":": " ", "!": "", " ": " ",
  quad: " ", qquad: "  ", colon: ":", backslash: "\\",
  iiint: "∭", bigcup: "⋃", bigcap: "⋂", bigvee: "⋁", bigwedge: "⋀", bigoplus: "⨁", bigotimes: "⨂",
  Updownarrow: "⇕", updownarrow: "↕", Uparrow: "⇑", Downarrow: "⇓",
  lvert: "|", rvert: "|", lVert: "‖", rVert: "‖", lparen: "(", rparen: ")", lt: "<", gt: ">",
  nexists: "∄", nmid: "∤", nparallel: "∦", nsubseteq: "⊈", nsupseteq: "⊉", subsetneq: "⊊", supsetneq: "⊋",
  nleq: "≰", ngeq: "≱", nsim: "≁", ncong: "≇", leqslant: "⩽", geqslant: "⩾", lesssim: "≲", gtrsim: "≳",
  prec: "≺", succ: "≻", preceq: "⪯", succeq: "⪰", asymp: "≍", doteq: "≐", triangleq: "≜", coloneqq: "≔",
  coloneq: "≔", eqqcolon: "≕", longrightarrow: "⟶", longleftarrow: "⟵", longleftrightarrow: "⟷",
  Longrightarrow: "⟹", Longleftarrow: "⟸", Longleftrightarrow: "⟺", impliedby: "⟸", longmapsto: "⟼",
  hookrightarrow: "↪", hookleftarrow: "↩", twoheadrightarrow: "↠", rightsquigarrow: "⇝", leadsto: "⇝",
  rightleftharpoons: "⇌", nearrow: "↗", searrow: "↘", swarrow: "↙", nwarrow: "↖", dagger: "†", ddagger: "‡",
  odot: "⊙", ominus: "⊖", oslash: "⊘", bigodot: "⨀", sqcup: "⊔", sqcap: "⊓", bigsqcup: "⨆", uplus: "⊎",
  sqsubseteq: "⊑", sqsupseteq: "⊒", triangle: "△", triangleleft: "◁", triangleright: "▷", diamond: "⋄",
  square: "□", Box: "□", blacksquare: "■", dashv: "⊣", vDash: "⊨", Vdash: "⊩", ltimes: "⋉", rtimes: "⋊",
  bowtie: "⋈", wr: "≀", complement: "∁", wp: "℘", imath: "ı", jmath: "ȷ", smallsetminus: "∖", checkmark: "✓",
};
// \not before a relation: the struck glyph where Unicode has one, else a combining stroke over what follows.
const NEGATED = { "=": "≠", "&lt;": "≮", "&gt;": "≯", "∈": "∉", "∋": "∌", "⊂": "⊄", "⊃": "⊅", "⊆": "⊈", "⊇": "⊉",
  "≡": "≢", "∼": "≁", "≃": "≄", "≅": "≇", "≈": "≉", "∃": "∄", "∣": "∤", "∥": "∦", "≤": "≰", "≥": "≱", "≺": "⊀",
  "≻": "⊁", "⊢": "⊬", "⊨": "⊭" };
const NAMES = new Set(("sin cos tan cot sec csc arcsin arccos arctan sinh cosh tanh log ln lg exp lim limsup liminf "
  + "max min sup inf det dim ker gcd lcm deg arg Pr mod bmod").split(" "));
const MATH_ALPHABETS = {
  mathbb: { upper: 0x1d538, lower: 0x1d552, digit: 0x1d7d8,
    exceptions: { C: "ℂ", H: "ℍ", N: "ℕ", P: "ℙ", Q: "ℚ", R: "ℝ", Z: "ℤ" } },
  mathcal: { upper: 0x1d49c, lower: 0x1d4b6, exceptions: { B: "ℬ", E: "ℰ", F: "ℱ", H: "ℋ", I: "ℐ", L: "ℒ", M: "ℳ",
    R: "ℛ", e: "ℯ", g: "ℊ", o: "ℴ" } },
  mathfrak: { upper: 0x1d504, lower: 0x1d51e, exceptions: { C: "ℭ", H: "ℌ", I: "ℑ", R: "ℜ", Z: "ℨ" } },
};
MATH_ALPHABETS.mathscr = MATH_ALPHABETS.mathcal;
// The wide ones are the characters Chromium stretches over the whole base: ^, ¯ and → stay one letter wide.
const ACCENTS = { hat: "^", widehat: "\u0302", tilde: "~", widetilde: "~", dot: "˙", ddot: "¨", vec: "→",
  acute: "´", grave: "`", check: "ˇ", breve: "˘", bar: "¯", overline: "‾", overrightarrow: "\u20d7",
  overleftarrow: "←", overbrace: "⏞", underbrace: "⏟", underline: "_" };
const MATH_SPACES = { ",": ".167em", ":": ".222em", ";": ".278em", "!": "-.167em", " ": ".333em",
  quad: "1em", qquad: "2em", enspace: ".5em", thinspace: ".167em" };
const MATH_ENVS = new Set(("matrix pmatrix bmatrix Bmatrix vmatrix Vmatrix smallmatrix cases aligned align align* "
  + "gathered gather gather* split equation equation* displaymath array dcases "
  + "multline multline* eqnarray eqnarray*").split(" "));
// Environments that are math with no dollars around them, which is how a model sometimes writes a numbered equation.
const BARE_ENVS = /^\s*\\begin\{(equation\*?|align\*?|gather\*?)\}/;
const TEXT_SPACES = { ",": "\u2009", ":": "\u2005", ";": "\u2004", "!": "", quad: "\u2003", qquad: "\u2003\u2003" };
const MATH_STYLES = { mathrm: "normal", mathit: "italic", mathbf: "bold", boldsymbol: "bold-italic",
  bm: "bold-italic", mathsf: "sans-serif", mathtt: "monospace", mathcal: "script", mathscr: "script",
  mathfrak: "fraktur" };

// Native MathML supplies layout, stretchy fences and accessibility without a font download or a TeX runtime.
// This is a bounded, deliberately non-executable TeX subset. Unknown or unfinished input stays visible as source.
function tex(source, display = false, nested = 0) {
  const src = String(source);
  if (src.length > 12000 || nested > 4) return null;
  let at = 0, depth = 0, steps = 0;
  const fail = () => { throw new Error("unsupported math"); };
  const tag = (name, body, attrs = "") => `<${name}${attrs}>${body}</${name}>`;
  const row = (body) => tag("mrow", body);
  const op = (text, attrs = "") => tag("mo", esc(text), attrs);
  const skip = () => {
    while (at < src.length) {
      if (/\s/.test(src[at])) at++;
      else if (src[at] === "%") { while (at < src.length && src[at] !== "\n") at++; }
      else break;
    }
  };
  const readCommand = () => {
    const m = /^\\([a-zA-Z]+|[^\n])/.exec(src.slice(at));
    if (!m) fail();
    at += m[0].length;
    return m[1];
  };
  const raw = () => {
    skip();
    if (src[at++] !== "{") fail();
    const start = at;
    let nested = 1;
    while (at < src.length) {
      const ch = src[at++];
      if (ch === "\\") { at++; continue; }
      if (ch === "{" && ++nested > 64) fail();
      if (ch === "}" && --nested === 0) return src.slice(start, at - 1);
    }
    return fail();
  };
  const group = () => {
    skip();
    if (src[at] !== "{") return atom(true).html;
    at++;
    const html = seq(() => src[at] === "}");
    if (src[at++] !== "}") fail();
    return html;
  };
  const delimiter = () => {
    skip();
    const escaped = src[at] === "\\", value = escaped ? readCommand() : src[at++];
    const text = escaped ? Object.hasOwn(SYMBOLS, value) ? SYMBOLS[value] : value
      : ({ "<": "⟨", ">": "⟩" })[value] || value;
    if (text === ".") return "";
    if (!text || !"()[]{}|‖⟨⟩⌊⌋⌈⌉/\\↑↓↕⇑⇓⇕".includes(text)) fail();
    return op(text, ' stretchy="true" fence="true"');
  };
  const table = (env = "") => {
    const rows = [];
    let alignment = "", cells = [], bars = [], ruled = false;
    const rules = [];                                 // rows with an \hline above them
    if (env === "array") {
      skip();
      if (/^\[[tbc]\]/.test(src.slice(at))) at += 3;
      const spec = raw().replace(/\s/g, ""), columns = spec.replace(/\|/g, "");
      if (!/^[lcr|]{1,64}$/.test(spec) || !/^[lcr]{1,32}$/.test(columns)) fail();
      alignment = [...columns].map((c) => ({ l: "left", c: "center", r: "right" })[c]).join(" ");
      // a | in the column spec is a rule on that side of the column it touches
      let column = 0;
      for (const c of spec) { if (c === "|") bars.push(column); else column++; }
    }
    const hlines = () => {
      skip();
      while (env === "array" && /^\\hline(?![A-Za-z])/.test(src.slice(at))) { at += 6; ruled = true; skip(); }
    };
    const ending = () => env === "substack" ? src[at] === "}"
      : env ? src.startsWith("\\end", at) : at === src.length;
    const finish = () => {
      if (env === "substack") at++;
      else if (env && (readCommand() !== "end" || raw() !== env)) fail();
    };
    hlines();
    if (ruled) { rules.push(0); ruled = false; }
    while (true) {
      if (++steps > 6000 || cells.length >= 32 || rows.length >= 256) fail();
      cells.push(seq(() => ending() || src[at] === "&" || src.startsWith("\\\\", at)));
      skip();
      if (ending()) {
        rows.push(cells);
        finish();
        break;
      }
      if (src[at] === "&") { at++; continue; }
      if (!src.startsWith("\\\\", at)) fail();
      at += 2;
      // \\[6pt] asks for more room under the row; the length is not something to print
      at += (/^\*?(?:\[\s*-?[\d.]+\s*[a-z]{2}\s*\])?/.exec(src.slice(at)) || [""])[0].length;
      rows.push(cells);
      cells = [];
      hlines();
      if (ruled) { rules.push(rows.length); ruled = false; }
      if (ending()) {
        finish();
        break;
      }
    }
    if (!env && rows.length === 1 && rows[0].length === 1) return rows[0][0];
    const columns = Math.max(...rows.map((r) => r.length));
    if (columns > 32 || rows.length > 256) fail();
    if (/^(align|split)/.test(env)) {
      alignment = Array.from({ length: columns }, (_, i) => i % 2 ? "left" : "right").join(" ");
    } else if (env === "cases" || env === "dcases") alignment = "left left";
    else if (env.startsWith("eqnarray")) alignment = "right center left";
    const multline = env.startsWith("multline") && rows.length > 1;   // first line left, last right, the rest centred
    const aligned = /^(align|split)/.test(env);
    const attrs = ` columnalign="${alignment || "center"}" class="${aligned ? "m-aligned" : "m-matrix"}"`;
    // MathML Core (Chromium) uses CSS alignment/spacing rather than the legacy mtable attributes.
    const aligns = (alignment || "center").split(" ");
    const html = tag("mtable", rows.map((r, y) => tag("mtr", r.map((cell, i) => {
      const align = multline && !y ? "left" : multline && y === rows.length - 1 ? "right"
        : aligns[Math.min(i, aligns.length - 1)];
      const lines = (bars.includes(i) ? " m-rule-l" : "")
        + (bars.includes(i + 1) && i === columns - 1 ? " m-rule-r" : "")
        + (rules.includes(y) ? " m-rule-t" : "")
        + (rules.includes(y + 1) && y === rows.length - 1 ? " m-rule-b" : "");
      return tag("mtd", env === "dcases" ? tag("mstyle", cell, ' displaystyle="true"') : cell,
        ` class="m-${align}${lines}"`);
    }).join(""))).join(""), attrs);
    const fences = { pmatrix: ["(", ")"], bmatrix: ["[", "]"], Bmatrix: ["{", "}"],
      vmatrix: ["|", "|"], Vmatrix: ["‖", "‖"], cases: ["{", ""], dcases: ["{", ""] };
    if (!Object.hasOwn(fences, env)) return html;
    const [left, right] = fences[env];
    return row(op(left, ' stretchy="true" fence="true"') + html
      + (right ? op(right, ' stretchy="true" fence="true"') : ""));
  };
  const command = () => {
    const name = readCommand();
    if (["frac", "dfrac", "tfrac", "cfrac", "binom", "dbinom", "tbinom"].includes(name)) {
      const binom = name.endsWith("binom");
      let html = tag("mfrac", group() + group(), binom ? ' linethickness="0"' : "");
      if (binom) html = row(op("(") + html + op(")"));
      if (/^[dtc]/.test(name)) html = tag("mstyle", html, ` displaystyle="${name[0] !== "t"}"`);
      return { html };
    }
    if (name === "sqrt") {
      skip();
      let index = "";
      if (src[at] === "[") {
        // the index ends at its own bracket, not at one inside it: \sqrt[a[0]]{x}
        let close = ++at, open = 1;
        for (; close < src.length; close++) {
          if (src[close] === "\\") close++;
          else if (/[[{]/.test(src[close])) open++;
          else if (/[\]}]/.test(src[close]) && --open === 0) break;
        }
        if (src[close] !== "]") fail();
        index = seq(() => at >= close);
        if (at++ !== close) fail();
      }
      return { html: index ? tag("mroot", group() + index) : tag("msqrt", group()) };
    }
    if (name === "left") {
      const left = delimiter(), body = seq(() => /^\\right\b/.test(src.slice(at)));
      if (readCommand() !== "right") fail();
      return { html: row(left + body + delimiter()) };
    }
    if (name === "middle") return { html: delimiter() };
    if (/^(?:big|Big|bigg|Bigg)[lrm]?$/.test(name)) {
      const size = { big: "1.2em", Big: "1.6em", bigg: "2em", Bigg: "2.4em" }[name.replace(/[lrm]$/, "")];
      return { html: delimiter().replace('<mo ', `<mo minsize="${size}" maxsize="${size}" `) };
    }
    if (name === "substack") {
      skip();
      if (src[at++] !== "{") fail();
      return { html: tag("mstyle", table("substack"), ' displaystyle="false"') };
    }
    if (name === "begin") {
      const env = raw();
      if (!MATH_ENVS.has(env)) fail();
      return { html: table(env) };
    }
    if (["text", "textrm", "textit", "textbf", "mbox", "operatorname"].includes(name)) {
      const limits = name === "operatorname" && src[at] === "*";
      if (limits) at++;
      const text = raw();
      if (/\\(?![{}%$&#_\\ ,:;!]|q?quad(?![A-Za-z]))/.test(text)) fail();
      const plain = (part) => part.replace(/\\(q?quad|[,:;!])\s*/g, (_, space) => TEXT_SPACES[space])
        .replace(/\\([{}%$&#_\\ ])/g, "$1");
      const attrs = name === "textbf" ? ' class="m-textbf"'
        : name === "textit" ? ' class="m-textit"' : "";
      if (name === "operatorname") return { html: tag("mo", esc(plain(text)), attrs), limits };
      // $...$ inside \text{...} goes back to math, as in "if $x > 0$"; a lone dollar is a dollar
      const parts = text.split(/(?<!\\)\$/);
      if (parts.length < 3 || parts.length % 2 === 0) return { html: tag("mtext", esc(plain(text)), attrs) };
      return { html: row(parts.map((part, i) => {
        if (i % 2 === 0) return part ? tag("mtext", esc(plain(part)), attrs) : "";
        return tex(part, false, nested + 1) ?? fail();
      }).join("")) };
    }
    if (Object.hasOwn(MATH_ALPHABETS, name)) {
      const alphabet = MATH_ALPHABETS[name];
      const body = group().replace(/<mi>([A-Za-z])<\/mi>/g, (_, c) => {
        const letter = alphabet.exceptions[c] || String.fromCodePoint(c.charCodeAt(0)
          + (/[A-Z]/.test(c) ? alphabet.upper - 65 : alphabet.lower - 97));
        return tag("mi", letter, ' mathvariant="normal"');
      }).replace(/<mn>(\d+)<\/mn>/g, (whole, digits) => !alphabet.digit ? whole    // the indicator 𝟙
        : tag("mn", [...digits].map((d) => String.fromCodePoint(alphabet.digit + Number(d))).join("")));
      return { html: body };
    }
    if (Object.hasOwn(MATH_STYLES, name)) {
      return { html: tag("mstyle", group(), ` mathvariant="${MATH_STYLES[name]}" class="m-${name}"`) };
    }
    if (Object.hasOwn(ACCENTS, name)) {
      const below = name === "underline" || name === "underbrace";
      return { html: tag(below ? "munder" : "mover", group() + op(ACCENTS[name], ' stretchy="true"'),
        below ? ' accentunder="true"' : ' accent="true"'), forceLimits: name.endsWith("brace") };
    }
    if (["overset", "underset", "stackrel"].includes(name)) {
      const over = group(), base = group();
      return { html: tag(name === "underset" ? "munder" : "mover", base + over) };
    }
    if (["displaystyle", "textstyle", "scriptstyle", "scriptscriptstyle"].includes(name)) {
      const previous = display;
      display = name === "displaystyle";
      let body;
      try { body = seq(() => src[at] === "}" || src[at] === "&" || /^\\(?:\\|end\b|right\b)/.test(src.slice(at))); }
      finally { display = previous; }
      const size = name === "scriptstyle" ? "1" : name === "scriptscriptstyle" ? "2" : "0";
      return { html: tag("mstyle", body, ` displaystyle="${name === "displaystyle"}" scriptlevel="${size}"`) };
    }
    if (Object.hasOwn(MATH_SPACES, name)) return { html: `<mspace width="${MATH_SPACES[name]}"></mspace>` };
    if (name === "pmod") {
      return { html: row(`<mspace width="${display ? "1em" : ".444em"}"></mspace>` + op("(") + tag("mi", "mod")
        + '<mspace width=".333em"></mspace>' + group() + op(")")) };
    }
    if (/^[lr][vV]ert$/.test(name)) {                 // said to open or close, so both bars are set alike
      return { html: op(SYMBOLS[name], ` form="${name[0] === "l" ? "prefix" : "postfix"}" stretchy="false"`) };
    }
    if (name === "not") {
      const struck = /^<(mo|mi)[^>]*>([^<]+)<\/\1>$/.exec(atom(true).html);
      if (!struck) fail();
      return { html: tag("mo", NEGATED[struck[2]] || struck[2] + "\u0338") };
    }
    if (name === "nonumber" || name === "notag") return { html: "" };
    if (name === "label") { raw(); return { html: "" }; }
    if (name === "tag") {
      const bare = src[at] === "*";
      if (bare) at++;
      const label = raw();
      if (/[\\$]/.test(label)) fail();
      return { html: '<mspace width="2em"></mspace>' + tag("mtext", esc(bare ? label : `(${label})`)) };
    }
    if (name === "boxed") return { html: tag("mrow", group(), ' class="m-boxed"') };
    if (name === "phantom") return { html: tag("mphantom", group()) };
    if (name === "vphantom") return { html: tag("mpadded", tag("mphantom", group()), ' width="0"') };
    if (name === "hphantom") return { html: tag("mpadded", tag("mphantom", group()), ' height="0" depth="0"') };
    if (/^x(right|left|leftright|Right|Left|Leftright)arrow$/.test(name) || name === "xmapsto") {
      skip();
      let under = "";
      if (src[at] === "[") {
        at++;
        under = seq(() => src[at] === "]");
        if (src[at++] !== "]") fail();
      }
      // The long arrow as an identifier: Chromium sets a label far above an operator and does not stretch it anyway.
      const kind = name.slice(1), long = (/^[A-Z]/.test(kind) ? "Long" : "long") + kind.toLowerCase();
      const over = group(), arrow = tag("mi", SYMBOLS[long], ' mathvariant="normal"');
      const gap = '<mspace width=".278em"></mspace>';
      return { html: gap + (under ? tag("munderover", arrow + under + over) : tag("mover", arrow + over)) + gap };
    }
    if (NAMES.has(name)) {
      return { html: tag("mo", name === "bmod" ? "mod" : name, ' form="prefix"'),
        limits: /^(lim|limsup|liminf|max|min|sup|inf)$/.test(name) };
    }
    if (Object.hasOwn(SYMBOLS, name)) {
      const symbol = SYMBOLS[name];
      const large = /^(sum|prod|coprod|int|iint|iiint|oint|bigcup|bigcap|bigvee|bigwedge|bigoplus|bigotimes)$/
        .test(name);
      const identifier = /^[\p{L}]$/u.test(symbol);
      return { html: identifier ? tag("mi", symbol) : op(symbol, large ? ' largeop="true"' : ""),
        limits: large && !/int$/.test(name) };
    }
    return fail();
  };
  const atom = (single = false) => {
    if (++depth > 64 || ++steps > 6000) fail();
    try {
      skip();
      const c = src[at];
      if (c === undefined || /[}_^&]/.test(c)) fail();
      if (c === "\\") return command();
      if (c === "{") return { html: group() };
      const number = (single ? /^\d/ : /^(?:\d+(?:\.\d+)?|\.\d+)/).exec(src.slice(at));
      if (number) { at += number[0].length; return { html: tag("mn", number[0]) }; }
      const ch = String.fromCodePoint(src.codePointAt(at));
      at += ch.length;
      if (/[\p{L}\p{N}]/u.test(ch)) return { html: tag("mi", esc(ch)) };
      if (c === "~") return { html: '<mspace width=".333em"></mspace>' };
      return { html: op(({ "-": "−", "*": "∗", "'": "′" })[c] || ch,
        /[()[\]]/.test(c) ? ' stretchy="false"' : "") };
    } finally { depth--; }
  };
  const scripted = () => {
    const base = atom();
    let sub = "", sup = "", primes = "";
    let limits = base.forceLimits || (base.limits && display);
    while (true) {
      skip();
      const mode = /^\\(limits|nolimits)(?![A-Za-z])/.exec(src.slice(at));
      if (mode) {
        at += mode[0].length;
        limits = mode[1] === "limits";
        // Explicit limits stay above/below even when the operator dictionary would move them inline.
        if (limits) base.html = base.html.replace(/^<mo(?=[ >])/, '<mo movablelimits="false"');
        continue;
      }
      const kind = src[at];
      if (kind !== "_" && kind !== "^" && kind !== "'") break;
      at++;
      if (kind === "'") {
        if (sup || primes) fail();
        primes = "′";
        while (src[at] === "'") { primes += "′"; at++; }
      } else if (kind === "_") { if (sub) fail(); sub = group(); }
      else { if (sup) fail(); sup = group(); }
    }
    // an operator after the prime (A'^\top) is a mark there, not something to set space around
    if (primes) sup = sup ? row(op(primes) + sup.replace(/^<mo>/, '<mo lspace="0" rspace="0">')) : op(primes);
    if (!sub && !sup) return base.html;
    const name = limits ? sub && sup ? "munderover" : sub ? "munder" : "mover"
      : sub && sup ? "msubsup" : sub ? "msub" : "msup";
    return tag(name, base.html + sub + sup);
  };
  const seq = (stop) => {
    if (++depth > 64) fail();
    try {
      const out = [];
      skip();
      while (at < src.length && !stop()) {
        out.push(scripted());
        skip();
      }
      return row(out.join(""));
    } finally { depth--; }
  };
  try { return table(); } catch { return null; }
}

// Keep the original TeX in semantics for assistive tools; unsupported input is escaped, never silently dropped.
function mathHtml(source, display, block = false) {
  source = source.trim();
  const drawn = tex(source, display), cls = display ? "math display" : "math";
  if (drawn === null) return `<code class="${cls} m-src">${esc(source)}</code>`;
  const tag = block ? "div" : "span";
  return `<${tag} class="${cls}" title="${esc(source)}">`
    + `<math xmlns="http://www.w3.org/1998/Math/MathML" display="${display ? "block" : "inline"}">`
    + `<semantics>${drawn}<annotation encoding="application/x-tex">${esc(source)}</annotation></semantics>`
    + `</math></${tag}>`;
}

// Currency and shell variables are not math. Escaped dollars stay text, including inside an unfinished stream.
const INLINE_MATH = new RegExp([
  /(?<!\\)\\\(([\s\S]+?)\\\)/.source, /(?<!\\)\\\[([\s\S]+?)\\\]/.source,
  /(?<!\\)\$\$([\s\S]+?)(?<=(?<!\\)(?:\\\\)*)\$\$/.source,   // a row's \\ before the end does not escape it
  /(?<![\\$\w])\$(?=\S)((?:\\\$|[^$\n])+?)(?<=\S)(?<!\\)\$(?![\w$({])/.source,
].join("|"), "g");
// Short names, numbers and punctuation with no word among them are a formula too: f(x), O(n), (a, b), -x, n!.
const PLAIN_MATH = /^(?=.*[A-Za-z\d])(?!.*[A-Za-z]{3})[A-Za-z\d'()[\],.!:;*/\s-]+$/;
const looksLikeMath = (s) => /^\d+$/.test(s) || /^[A-Za-z]$/.test(s)
  || (/[\\^_=+<>{}|]|^[A-Za-z]{1,2}('*)$|^[A-Za-z]\w?\s*[-*/]\s*\w|\d/.test(s) || PLAIN_MATH.test(s))
  && !/^\d+([.,]\d+)?$/.test(s.trim());
// Where a line holds math, so that a | or a \| in a formula is left to the formula.
function mathSpans(line) {
  const spans = [];
  for (const m of line.replace(/`[^`\n]+`/g, (code) => " ".repeat(code.length)).matchAll(INLINE_MATH)) {
    if (m[4] === undefined || looksLikeMath(m[4])) spans.push([m.index, m.index + m[0].length]);
  }
  return spans;
}

// ---- Markdown -------------------------------------------------------------------------------------------------------
// Match escaped text without swallowing HTML entities used as quotes or angle brackets, or held inline markup.
function bareWebLinks(source, link) {
  const address = new RegExp(/(?<![\w/@.+-])https?:\/\//.source
    + /(?:(?!&(?:lt|gt|quot|#39);)[^\s<>\u0000-\u0003，。！？；：、“”‘’（）【】《》])+/.source, "gi");
  return source.replace(address, (whole) => {
    let href = whole;
    // Sentence punctuation and unmatched wrappers belong to the prose, not to the destination.
    while (href) {
      const last = href.slice(-1), open = { ")": "(", "]": "[", "}": "{" }[last];
      if (open) {
        if (href.split(last).length <= href.split(open).length) break;
      } else if (!/[.,;:!?*~]/.test(last) || /&(?:amp|lt|gt|quot|#39);$/.test(href)) break;
      href = href.slice(0, -1);
    }
    if (!/^https?:\/\/.+$/i.test(href)) return whole;
    return link(href, href) + whole.slice(href.length);
  });
}

function inline(source) {
  // code first, then math: a $ in `code` is code; both are put back once the rest is marked up
  const codes = [], maths = [];
  let s = String(source).replace(/[\u0000-\u0003]/g, "").replace(/`([^`\n]+)`/g, (_, code) => {
    codes.push(esc(code));
    return `\u0000${codes.length - 1}\u0000`;
  }).replace(INLINE_MATH, (whole, paren, bracket, double, dollar) => {
    const body = paren ?? bracket ?? double ?? dollar;
    if (dollar !== undefined && !looksLikeMath(dollar)) return whole;
    maths.push(mathHtml(body, double !== undefined || bracket !== undefined));
    return `\u0002${maths.length - 1}\u0002`;
  });
  s = esc(s);
  const links = [];
  const hold = (html) => { links.push(html); return `\u0001${links.length - 1}\u0001`; };
  // only web images are links here: a local path has no file endpoint in this viewer
  s = s.replace(/!\[([^\]\n]*)\]\(([^\s)]+)\)/g, (_, alt, src) => hold(/^https?:\/\//.test(src)
    ? webLink(src, alt || src)
    : (alt || src)));
  // an address may hold parentheses of its own (Wikipedia's do): a pair inside it is part of it
  const link = (href, text) => hold(webLink(href, text));
  const destination = new RegExp(/\[([^\]\n]+)\]\([ \t]*/.source
    + /(&lt;[^\n]*?&gt;|(?:[^\s()\u0000-\u0003]|\([^\s()\u0000-\u0003]*\))+)/.source
    + /(?:\s+&quot;[^\n]*?&quot;)?[ \t]*\)/.source, "g");
  s = s.replace(destination, (whole, text, raw) => {
    const href = raw.startsWith("&lt;") ? raw.slice(4, -4) : raw;
    if (!href || /[\u0000-\u0003]/.test(href)) return whole;
    if (/^https?:\/\//i.test(href)) return link(href, text);
    if (/^(?:[a-z][a-z0-9+.-]*:|[?#]|\/\/|\\)/i.test(href)
        && !/^file:\/\//i.test(href) && !/^[a-z]:[/\\]/i.test(href)) return whole;
    return hold(text);
  }).replace(/&lt;(https?:\/\/(?:(?!&(?:lt|gt);)[^\s\u0000-\u0003])+)&gt;/gi, (_, href) => link(href, href));
  s = bareWebLinks(s, link)
       .replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>")
       .replace(/(^|[^_\w])__([^_\n]+)__(?![_\w])/g, "$1<strong>$2</strong>")
       .replace(/(^|[^*\w])\*([^*\s][^*\n]*)\*(?![*\w])/g, "$1<em>$2</em>")
       .replace(/(^|[^_\w])_([^_\s][^_\n]*)_(?![_\w])/g, "$1<em>$2</em>")
       .replace(/~~([^~\n]+)~~/g, "<del>$1</del>")
       .replace(/\n/g, "<br>")
       .replace(/\u0001(\d+)\u0001/g, (_, i) => links[i])
       .replace(/\u0002(\d+)\u0002/g, (_, i) => maths[i]);
  return s.replace(/\u0000(\d+)\u0000/g, (_, i) => `<code>${codes[i]}</code>`);
}

function markdown(source) {
  const lines = String(source).replace(/\r\n?/g, "\n").split("\n");
  const out = [];
  let para = [];
  // a line break the model wrote stays one, as in the terminal and in other chat interfaces
  const flush = () => { if (para.length) { out.push(`<p>${inline(para.join("\n"))}</p>`); para = []; } };
  const cells = (row) => {                            // a | inside `code` or $math$ is not a column's edge
    const out = [], text = row.trim().replace(/^\|/, "").replace(/(?<!\\)\|$/, ""), spans = mathSpans(text);
    let cell = "", code = false;
    for (let at = 0; at < text.length; at++) {
      const ch = text[at];
      if (ch === "`") code = !code;
      if (ch !== "|" || spans.some(([from, to]) => at >= from && at < to)) cell += ch;   // \| in math is a norm
      else if (cell.endsWith("\\")) cell = cell.slice(0, -1) + "|";
      else if (code) cell += ch;
      else { out.push(cell.trim()); cell = ""; }
    }
    out.push(cell.trim());
    return out;
  };
  // Display math from line i, on one line or several: where it ends, and its html when nothing follows the close.
  const displayMath = (i) => {
    const open = /^\s*(\$\$|\\\[)/.exec(lines[i]), bare = !open && BARE_ENVS.exec(lines[i]);
    if (!open && !bare) return null;
    const close = bare ? `\\end{${bare[1]}}` : open[1] === "$$" ? "$$" : "\\]";
    const rest = bare ? lines[i] : lines[i].slice(open.index + open[0].length);
    const body = [];
    let end = rest.indexOf(close), j = i;
    if (end >= 0) body.push(rest.slice(0, end));
    else {
      body.push(rest);
      for (j = i + 1; j < lines.length && lines[j].indexOf(close) < 0; j++) body.push(lines[j]);
      if (j < lines.length) { end = lines[j].indexOf(close); body.push(lines[j].slice(0, end)); }
    }
    if (end < 0) return { end: i };                   // not closed (yet): text
    if ((j === i ? rest : lines[j]).slice(end + close.length).trim()) return { end: j, text: !bare };
    return { end: j, html: mathHtml(body.join("\n") + (bare ? close : ""), true, true) };
  };
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const fence = line.match(/^\s*(```+|~~~+)\s*([\w+#.-]*)/);
    const display = displayMath(i);
    if (fence) {
      flush();
      const body = [];
      for (i++; i < lines.length && !lines[i].trim().startsWith(fence[1]); i++) body.push(lines[i]);
      out.push(codeBlock(body.join("\n"), fence[2]));
    } else if (display && display.html) {
      flush();
      out.push(display.html);
      i = display.end;
    } else if (display && display.text) {             // more after the close: its lines are one paragraph's,
      para.push(...lines.slice(i, display.end + 1));  // so that "- x" inside the formula is not taken for a list
      i = display.end;
    } else if (/^#{1,6}\s/.test(line)) {
      flush();
      const tag = `h${line.match(/^#+/)[0].length}`;
      out.push(`<${tag}>${inline(line.replace(/^#+\s+/, "").replace(/\s+#+$/, ""))}</${tag}>`);
    } else if (/^\s*([-*_])(\s*\1){2,}\s*$/.test(line)) {
      flush();
      out.push("<hr>");
    } else if (/^\s*\|.*\|\s*$/.test(line) && /^\s*\|?[\s:|-]*-[\s:|-]*\|?\s*$/.test(lines[i + 1] || "")) {
      flush();
      const head = cells(line);
      const rows = [];
      for (i += 2; i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i]); i++) rows.push(cells(lines[i]));
      i--;
      out.push('<div class="table"><table><thead><tr>' + head.map((c) => `<th>${inline(c)}</th>`).join("")
               + "</tr></thead><tbody>"
               + rows.map((r) => "<tr>" + r.map((c) => `<td>${inline(c)}</td>`).join("") + "</tr>").join("")
               + "</tbody></table></div>");
    } else if (/^\s*([-*+]|\d+[.)])\s+/.test(line)) {
      flush();
      const stack = [];                                 // open lists, by the indent of their items
      let html = "";
      for (; i < lines.length; i++) {
        const item = lines[i].match(/^(\s*)([-*+]|\d+[.)])\s+(.*)$/);
        if (!item) {
          if (!lines[i].trim()) {                     // a blank line between items: the same list goes on
            const next = lines[i + 1] || "";
            if (stack.length && (/^\s*([-*+]|\d+[.)])\s+/.test(next) || /^\s{2,}\S/.test(next))) continue;
            break;
          }
          if (!(/^\s+/.test(lines[i]) && stack.length)) break;
          const inner = lines[i].match(/^(\s*)(```+|~~~+)\s*([\w+#.-]*)/);
          if (inner) {                                // a code block in an item, indented with it
            const body = [];
            for (i++; i < lines.length && !lines[i].trim().startsWith(inner[2]); i++) {
              body.push(lines[i].startsWith(inner[1]) ? lines[i].slice(inner[1].length) : lines[i].trimStart());
            }
            html += codeBlock(body.join("\n"), inner[3]);
            continue;
          }
          const shown = displayMath(i);               // display math in an item, indented with it
          if (shown && shown.html) { html += shown.html; i = shown.end; continue; }
          html += "<br>" + inline(lines[i].trim());   // an indented line goes on with the item above it
          continue;
        }
        const indent = item[1].length, tag = /\d/.test(item[2]) ? "ol" : "ul";
        while (stack.length && indent < stack[stack.length - 1].indent) html += `</li></${stack.pop().tag}>`;
        if (!stack.length || indent > stack[stack.length - 1].indent) {
          stack.push({ indent, tag });
          const start = tag === "ol" ? parseInt(item[2], 10) : 1;
          html += start !== 1 ? `<ol start="${start}">` : `<${tag}>`;
        } else {
          html += "</li>";
        }
        const box = item[3].match(/^\[( |x|X)\]\s+(.*)$/);
        html += box ? `<li class="task"><span class="box${box[1] === " " ? "" : " on"}"></span>${inline(box[2])}`
          : `<li>${inline(item[3])}`;
      }
      i--;
      while (stack.length) html += `</li></${stack.pop().tag}>`;
      out.push(html);
    } else if (/^\s*>/.test(line)) {
      flush();
      const quote = [];
      for (; i < lines.length && /^\s*>/.test(lines[i]); i++) quote.push(lines[i].replace(/^\s*>\s?/, ""));
      i--;
      out.push(`<blockquote>${markdown(quote.join("\n"))}</blockquote>`);
    } else if (!line.trim()) {
      flush();
    } else {
      para.push(line);
    }
  }
  flush();
  return out.join("\n");
}

global.freehandMd = { markdown: markdown };
})(window);
