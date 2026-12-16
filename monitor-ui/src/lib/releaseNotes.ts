import type { Locale } from '../i18n';

export type InlineToken =
  | { type: 'text'; value: string }
  | { type: 'code'; value: string }
  | { type: 'strong'; children: InlineToken[] }
  | { type: 'link'; label: string; href: string };

export interface ReleaseNoteBullet {
  title: string | null;
  summary: InlineToken[];
}

export interface ReleaseNoteSection {
  heading: string | null;
  items: ReleaseNoteBullet[];
}

const SKIP_SECTION_RE =
  /^(?:#{1,4}\s*)?(?:desktop\s+installers?|docker\b|full\s+changelog|assets?|checksums?|sha256|installation|how\s+to\s+install|macos\s+first\s+launch|windows\s+installer|manual\s+download)/i;

const WRAPPER_HEADING_RE =
  /^(?:#{1,4}\s*)?(?:release\s+highlights(?:\s*\([^)]*\))?|release\s+notes(?:\s*\([^)]*\))?|highlights(?:\s*[/／]\s*核心更新)?|核心更新|what'?s\s+changed|changelog)\s*$/i;

const FULL_CHANGELOG_LINE_RE = /^\*{0,2}full\s+changelog\*{0,2}\s*:/i;

const BULLET_LINE_RE = /^[-*•]\s+(.+)$/;
const HEADING_LINE_RE = /^#{1,4}\s+(.+)$/;
const STANDALONE_SECTION_RE =
  /^(?:Added|Fixed|Changed|Improved|Security|Deprecated|Removed|Highlights)(?:\s*[/／]\s*.+)?$/i;

const LEADING_BOLD_TITLE_RE = /^\*\*([^*]+?)\*\*\s*(?:[:：\-—–]\s*)?(.*)$/;

function isChineseLocale(locale: Locale): boolean {
  return locale === 'zh-CN' || locale === 'zh-TW';
}

function hasCjk(text: string): boolean {
  return /[\u3400-\u9fff]/.test(text);
}

/**
 * Picks the appropriate half of a bilingual "English Title / 中文标题" string
 * based on the active UI locale.
 */
export function selectBilingualText(raw: string, locale: Locale): string {
  const trimmed = raw.trim();
  if (!trimmed) return '';

  const splitMatch = trimmed.match(/^(.+?)\s*[/／]\s*(.+)$/);
  if (!splitMatch) return trimmed;

  const left = splitMatch[1].trim();
  const right = splitMatch[2].trim();
  if (!left || !right) return trimmed;

  const leftCjk = hasCjk(left);
  const rightCjk = hasCjk(right);
  // Only split when one side is CJK and the other is non-CJK (avoids splitting "Menu Bar / System Tray")
  if (leftCjk === rightCjk) return trimmed;

  if (isChineseLocale(locale)) {
    return leftCjk ? left : right;
  }
  return leftCjk ? right : left;
}

/**
 * Keeps release note bullet descriptions concise and scannable without severing
 * inline `code` or **bold** Markdown spans.
 */
function condenseDescription(raw: string, maxChars = 220): string {
  const text = raw.trim();
  if (!text || text.length <= maxChars) return text;

  // Prefer keeping the complete first sentence if it is informative enough.
  const sentenceEndRe = /(?<=[.!?。！？])\s+(?=[A-Z0-9\u3400-\u9fff*`])/g;
  let match: RegExpExecArray | null;
  while ((match = sentenceEndRe.exec(text)) !== null) {
    const candidate = text.slice(0, match.index).trim();
    if (candidate.length >= 60 && candidate.length <= maxChars && hasBalancedInlineSpans(candidate)) {
      return candidate;
    }
    if (match.index > maxChars) break;
  }

  // Otherwise trim safely at a word/punctuation boundary outside open backticks/bold markers.
  let cut = text.slice(0, maxChars);
  const lastSpace = Math.max(cut.lastIndexOf(' '), cut.lastIndexOf('，'), cut.lastIndexOf('；'), cut.lastIndexOf('、'));
  if (lastSpace > maxChars * 0.65) {
    cut = cut.slice(0, lastSpace);
  }
  cut = cut.replace(/[,;:，；：]+$/, '').trim();

  // Close or strip any dangling inline Markdown delimiters.
  if (!hasBalancedInlineSpans(cut)) {
    const lastTick = cut.lastIndexOf('`');
    if (countOccurrences(cut, '`') % 2 === 1 && lastTick >= 0) {
      cut = cut.slice(0, lastTick).trim();
    }
    const lastBold = cut.lastIndexOf('**');
    if (countOccurrences(cut, '**') % 2 === 1 && lastBold >= 0) {
      cut = cut.slice(0, lastBold).trim();
    }
  }
  cut = cut.replace(/[,;:(\[（【]+$/, '').trim();
  return cut ? `${cut}…` : text.slice(0, maxChars).trim() + '…';
}

function countOccurrences(text: string, needle: string): number {
  let count = 0;
  let idx = 0;
  while ((idx = text.indexOf(needle, idx)) !== -1) {
    count += 1;
    idx += needle.length;
  }
  return count;
}

function hasBalancedInlineSpans(text: string): boolean {
  return countOccurrences(text, '`') % 2 === 0 && countOccurrences(text, '**') % 2 === 0;
}

function isSafeHttpUrl(url: string): boolean {
  const trimmed = url.trim();
  return /^https?:\/\/[^\s<>]+$/i.test(trimmed);
}

/**
 * Pure, XSS-safe inline Markdown tokenizer supporting:
 * - `inline code`
 * - **bold** (including nested `inline code` inside bold)
 * - [label](https://...) (http/https only)
 * Strips stray unmatched ** or ` markers so raw Markdown tokens never leak into UI.
 */
export function parseInlineMarkdown(input: string, allowBold = true): InlineToken[] {
  const tokens: InlineToken[] = [];
  let i = 0;
  let textBuf = '';

  const flushText = () => {
    if (!textBuf) return;
    // Strip any stray unclosed ** or ` so no raw Markdown noise ever shows up.
    const cleaned = textBuf.replace(/\*\*/g, '').replace(/`/g, '');
    if (cleaned) {
      tokens.push({ type: 'text', value: cleaned });
    }
    textBuf = '';
  };

  while (i < input.length) {
    // Inline code: `...`
    if (input[i] === '`') {
      const end = input.indexOf('`', i + 1);
      if (end > i + 1) {
        flushText();
        tokens.push({ type: 'code', value: input.slice(i + 1, end) });
        i = end + 1;
        continue;
      }
      // Stray backtick — skip cleanly
      i += 1;
      continue;
    }

    // Bold: **...**
    if (allowBold && input[i] === '*' && input[i + 1] === '*') {
      const end = input.indexOf('**', i + 2);
      if (end > i + 2) {
        flushText();
        const inner = input.slice(i + 2, end);
        const children = parseInlineMarkdown(inner, false);
        if (children.length > 0) {
          tokens.push({ type: 'strong', children });
        }
        i = end + 2;
        continue;
      }
      i += 2;
      continue;
    }

    // Link: [label](url)
    if (input[i] === '[') {
      const closeBracket = input.indexOf(']', i + 1);
      if (closeBracket > i + 1 && input[closeBracket + 1] === '(') {
        const closeParen = input.indexOf(')', closeBracket + 2);
        if (closeParen > closeBracket + 2) {
          const label = input.slice(i + 1, closeBracket).trim();
          const href = input.slice(closeBracket + 2, closeParen).trim();
          flushText();
          if (label && isSafeHttpUrl(href)) {
            tokens.push({ type: 'link', label, href });
          } else if (label) {
            tokens.push({ type: 'text', value: label });
          }
          i = closeParen + 1;
          continue;
        }
      }
    }

    textBuf += input[i];
    i += 1;
  }

  flushText();
  return tokens;
}

/**
 * Extracts structured, concise user-facing highlight sections from raw GitHub Release
 * bodies or Tauri `latest.json` notes.
 */
export function parseReleaseNotes(rawNotes: string, locale: Locale): ReleaseNoteSection[] {
  if (!rawNotes || !rawNotes.trim()) return [];

  const sections: ReleaseNoteSection[] = [];
  let currentSection: ReleaseNoteSection = { heading: null, items: [] };
  let skippingSection = false;
  let inCodeFence = false;

  const commitSection = () => {
    if (currentSection.items.length > 0) {
      sections.push(currentSection);
    }
  };

  const lines = rawNotes.replace(/\r\n?/g, '\n').split('\n');

  for (const rawLine of lines) {
    const trimmed = rawLine.trim();

    if (trimmed.startsWith('```')) {
      inCodeFence = !inCodeFence;
      continue;
    }
    if (inCodeFence) continue;
    if (!trimmed) continue;
    if (/^[-*_]{3,}$/.test(trimmed)) continue;
    if (FULL_CHANGELOG_LINE_RE.test(trimmed)) continue;
    if (trimmed.startsWith('>')) continue;

    const headingMatch = trimmed.match(HEADING_LINE_RE);
    if (headingMatch) {
      const headingText = headingMatch[1].trim();
      if (SKIP_SECTION_RE.test(headingText)) {
        skippingSection = true;
        continue;
      }
      skippingSection = false;
      if (WRAPPER_HEADING_RE.test(headingText)) {
        continue;
      }
      commitSection();
      currentSection = {
        heading: selectBilingualText(headingText, locale),
        items: [],
      };
      continue;
    }

    if (SKIP_SECTION_RE.test(trimmed)) {
      skippingSection = true;
      continue;
    }
    if (skippingSection) continue;

    if (WRAPPER_HEADING_RE.test(trimmed)) {
      continue;
    }

    // Legacy `extract_release_notes.py` stripped `### ` from subheadings (e.g., "Fixed / 问题修复")
    if (STANDALONE_SECTION_RE.test(trimmed) && !BULLET_LINE_RE.test(trimmed)) {
      commitSection();
      currentSection = {
        heading: selectBilingualText(trimmed, locale),
        items: [],
      };
      continue;
    }

    const bulletMatch = trimmed.match(BULLET_LINE_RE);
    const bodyText = bulletMatch ? bulletMatch[1].trim() : trimmed;
    if (!bodyText) continue;

    const titleMatch = bodyText.match(LEADING_BOLD_TITLE_RE);
    if (titleMatch) {
      const rawTitle = titleMatch[1].trim();
      const rawDesc = titleMatch[2].trim();
      const localizedTitle = selectBilingualText(rawTitle, locale);
      const condensed = rawDesc ? condenseDescription(rawDesc) : '';
      currentSection.items.push({
        title: localizedTitle || null,
        summary: condensed ? parseInlineMarkdown(condensed) : [],
      });
    } else {
      const condensed = condenseDescription(bodyText);
      currentSection.items.push({
        title: null,
        summary: parseInlineMarkdown(condensed),
      });
    }
  }

  commitSection();
  return sections;
}
