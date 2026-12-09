// The interviewers you can pick. Each has a name, a role, a drawn portrait (no real person's face)
// and the browser voices that suit it, best first. Only the page uses these; the interview graph
// and its prompts do not change with the persona.
(function (root) {
  "use strict";

  const FACE = (skin, line) => `
    <ellipse cx="40" cy="59" rx="3.5" ry="5" fill="${skin}"/>
    <ellipse cx="80" cy="59" rx="3.5" ry="5" fill="${skin}"/>
    <ellipse cx="60" cy="57" rx="20" ry="24" fill="${skin}"/>
    <circle cx="52" cy="58" r="2.1" fill="#2a1d1a"/>
    <circle cx="68" cy="58" r="2.1" fill="#2a1d1a"/>
    <path d="M60 61 Q58.2 66 60.8 67.2" stroke="${line}" stroke-width="1.4" fill="none" stroke-linecap="round"/>
    <path d="M53 72 Q60 77 67 72" stroke="${line}" stroke-width="2" fill="none" stroke-linecap="round"/>`;

  const PERSONAS = [
    {
      id: "ananya",
      name: "Ananya Rao",
      title: "Senior Product Manager",
      blurb: "Warm and structured. Digs into how you decided.",
      voice: { lang: "en-IN", prefer: [/Neerja/i, /Heera/i, /UK English Female/i, /Sonia|Libby|Aria|Jenny|Zira|Female/i], pitch: 1.0, rate: 0.92 },
      portrait: `<svg viewBox="0 0 120 120" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
        <rect width="120" height="120" fill="#ECE8FB"/>
        <path d="M33 60 Q28 26 60 23 Q92 26 87 60 L92 104 L28 104 Z" fill="#2B1B17"/>
        <path d="M16 120 Q18 92 60 88 Q102 92 104 120 Z" fill="#8C2F39"/>
        <path d="M48 89 Q60 99 72 89" fill="none" stroke="#6E2330" stroke-width="2"/>
        <rect x="52" y="72" width="16" height="18" rx="7" fill="#C98E6B"/>
        ${FACE("#D9A07C", "#8A4A3A")}
        <path d="M51 53 Q54 51 57 53 M63 53 Q66 51 69 53" stroke="#2B1B17" stroke-width="1.6" fill="none" stroke-linecap="round"/>
        <path d="M39 55 Q38 31 60 30 Q82 31 81 55 Q76 38 62 39 Q54 40 47 45 Q42 49 39 55 Z" fill="#2B1B17"/>
        <circle cx="40" cy="66" r="2" fill="#E8B04B"/><circle cx="80" cy="66" r="2" fill="#E8B04B"/>
      </svg>`,
    },
    {
      id: "arjun",
      name: "Arjun Mehta",
      title: "Group Product Manager",
      blurb: "Direct and fast. Pushes on numbers and trade-offs.",
      voice: { lang: "en-IN", prefer: [/Prabhat/i, /Ravi/i, /UK English Male/i, /Ryan|Guy|Thomas|David|Mark|Male/i], pitch: 0.97, rate: 0.93 },
      portrait: `<svg viewBox="0 0 120 120" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
        <rect width="120" height="120" fill="#E3EEF9"/>
        <path d="M16 120 Q18 92 60 88 Q102 92 104 120 Z" fill="#1F3A5F"/>
        <path d="M49 89 L60 106 L71 89 Z" fill="#F4F6F8"/>
        <path d="M60 96 L57 104 L60 112 L63 104 Z" fill="#9C2B2B"/>
        <rect x="52" y="72" width="16" height="18" rx="7" fill="#B9805E"/>
        ${FACE("#C68C67", "#7A4330")}
        <path d="M41 63 Q43 85 60 85 Q77 85 79 63 Q75 74 67 74 Q60 71 53 74 Q45 74 41 63 Z" fill="#2A211D"/>
        <path d="M53 72.5 Q60 76 67 72.5" stroke="#F1E3DA" stroke-width="1.6" fill="none" stroke-linecap="round"/>
        <path d="M50 53 Q54 50.5 57 52.5 M63 52.5 Q66 50.5 70 53" stroke="#2A211D" stroke-width="2.2" fill="none" stroke-linecap="round"/>
        <path d="M39 53 Q37 29 60 28 Q83 29 81 53 Q79 40 70 38 Q60 34 49 38 Q42 42 39 53 Z" fill="#2A211D"/>
      </svg>`,
    },
    {
      id: "kavya",
      name: "Kavya Nair",
      title: "Director of Product",
      blurb: "Calm and strategic. Asks why it mattered to the business.",
      voice: { lang: "en-IN", prefer: [/Neerja/i, /Heera/i, /UK English Female/i, /Sonia|Libby|Aria|Jenny|Zira|Female/i], pitch: 0.95, rate: 0.9 },
      portrait: `<svg viewBox="0 0 120 120" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
        <rect width="120" height="120" fill="#E1F3EE"/>
        <circle cx="60" cy="23" r="11" fill="#1E1512"/>
        <path d="M16 120 Q18 92 60 88 Q102 92 104 120 Z" fill="#0F6E56"/>
        <path d="M46 90 Q60 102 74 90" fill="none" stroke="#F4F6F8" stroke-width="3"/>
        <rect x="52" y="72" width="16" height="18" rx="7" fill="#A86F4E"/>
        ${FACE("#B97B57", "#6B3726")}
        <rect x="45" y="52" width="13" height="11" rx="4" fill="none" stroke="#3B2A24" stroke-width="1.6"/>
        <rect x="62" y="52" width="13" height="11" rx="4" fill="none" stroke="#3B2A24" stroke-width="1.6"/>
        <path d="M58 57 L62 57" stroke="#3B2A24" stroke-width="1.6"/>
        <path d="M39 55 Q38 31 60 31 Q82 31 81 55 Q77 41 60 39 Q43 41 39 55 Z" fill="#1E1512"/>
      </svg>`,
    },
  ];

  // The best installed voice for a persona: its preferred names first, then its language, then any English.
  function voiceFor(persona, voices) {
    const english = voices.filter((v) => /^en/i.test(v.lang));
    // Natural (neural) voices first: they sound far softer than the older ones.
    for (const re of persona.voice.prefer) {
      const natural = english.find((v) => re.test(v.name) && /natural|online/i.test(v.name));
      if (natural) return natural;
    }
    for (const re of persona.voice.prefer) {
      const any = english.find((v) => re.test(v.name));
      if (any) return any;
    }
    return english.find((v) => v.lang === persona.voice.lang) || english[0] || null;
  }

  function byId(id) {
    return PERSONAS.find((p) => p.id === id) || PERSONAS[0];
  }

  function initials(name) {
    const parts = (name || "").trim().split(/\s+/).filter(Boolean);
    return ((parts[0] || "Y")[0] + (parts.length > 1 ? parts[parts.length - 1][0] : "")).toUpperCase();
  }

  function isNatural(voice) {
    return !!voice && /natural|online/i.test(voice.name);
  }

  const api = { PERSONAS, voiceFor, byId, initials, isNatural };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.Personas = api;
})(typeof window !== "undefined" ? window : globalThis);
