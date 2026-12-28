import { getRepository } from './repo/index.ts';
import { readText } from './repo/files.ts';
import { readmeListItem, readmeParagraph, readmeSection, splitAtTable, withoutParagraphs } from './repo/readme.ts';
import { codeBlocks, codeSpans } from './repo/tables.ts';
import { renderInline, renderMarkdown } from './markdown.ts';

/**
 * README text the site shows word for word. Rendering it from the README, rather than restating
 * it, keeps install, uninstall and compatibility notes from drifting apart. The tests, CI and bug
 * reports are quoted the same way from CONTRIBUTING.md, where the README sends contributors.
 */

/**
 * README headings that have a home on this site, by the id GitHub gives them. The install page
 * uses the same ids, so the README's own in-page links keep working when its text is shown here.
 */
export const readmeAnchors: Readonly<Record<string, string>> = {
  install: '/start#ways',
  'install-with-the-installer-script': '/start#install',
  'install-with-the-skills-cli': '/start#skills-cli',
  'install-as-a-claude-code-plugin': '/start#plugin',
  'install-as-a-codex-or-copilot-plugin': '/start#codex-copilot',
  'install-with-gemini-cli': '/start#gemini',
  'install-with-the-github-cli': '/start#github-cli',
  uninstall: '/start#uninstall',
  'claude-apps-and-cloud-sessions': '/start#claude-apps-and-cloud-sessions',
  'without-an-account-plugin': '/start#without-an-account-plugin',
  compatibility: '/start#compatibility',
};

/**
 * The README subsection about install.py. Its first shell block is the clone and the installer
 * run, and its first sentence names the systems and Python it needs.
 */
export const INSTALLER_HEADING = 'Install with the installer script';

const GUIDE = 'CONTRIBUTING.md';

function source() {
  const repo = getRepository();
  return {
    readme: readText(repo.root, 'README.md'),
    names: new Set(repo.skills.map((skill) => skill.name)),
  };
}

/** The contributing guide, read only by the functions that quote it. */
const guide = () => readText(getRepository().root, GUIDE);

async function render(markdown: string, headingOffset = 1): Promise<string> {
  const { names } = source();
  const { html } = await renderMarkdown(markdown, 'README.md', names, {
    headingOffset,
    anchors: readmeAnchors,
    copyShell: true,
  });
  return html;
}

/**
 * A README section, or only its text before the first subsection. `omit` leaves out paragraphs,
 * by their opening words, that the page shows somewhere else. The page gives the section an h2, so
 * its topmost headings become h3, however deep they are in the README.
 */
export function readmeHtml(heading: string, options: { subsections?: boolean; omit?: readonly string[] } = {}): Promise<string> {
  const { omit = [], ...sectionOptions } = options;
  const section = readmeSection(source().readme, heading, sectionOptions);
  const shown = omit.length > 0 ? withoutParagraphs(section, omit) : section;
  const levels = [...shown.replace(/^```[\s\S]*?^```/gm, '').matchAll(/^(#{1,6}) /gm)].map((m) => (m[1] ?? '').length);
  return render(shown, levels.length > 0 ? 3 - Math.min(...levels) : 0);
}

/** A README section's text before and after its table, for pages that build the table themselves. */
export async function readmeAroundTable(heading: string): Promise<{ before: string; after: string }> {
  const { before, after } = splitAtTable(readmeSection(source().readme, heading, { subsections: false }));
  return { before: await render(before), after: await render(after) };
}

/** One README paragraph, found by its opening words. */
export function readmeParagraphHtml(start: string): Promise<string> {
  return render(readmeParagraph(source().readme, start));
}

/** One README paragraph without its wrapping <p>, for use inside other markup. */
export function readmeSentenceHtml(start: string): Promise<string> {
  const { readme, names } = source();
  return renderInline(readmeParagraph(readme, start), 'README.md', names, { anchors: readmeAnchors });
}

/** One bulleted note from a README section, found by its bold lead. */
export function readmeListItemHtml(heading: string, lead: string): Promise<string> {
  return render(readmeListItem(readmeSection(source().readme, heading), lead));
}

/** The README's warning about full delivery, as a blockquote's text. */
export function deliveryWarningHtml(): Promise<string> {
  const quote = readmeParagraph(source().readme, '> **Full delivery');
  return render(quote.replace(/^> ?/gm, ''));
}

/** The commands in one of the README's shell blocks under a heading, the first unless `index` says otherwise, one per line. */
export function readmeCommandLines(heading: string, index = 0): string[] {
  const block = codeBlocks(readmeSection(source().readme, heading, { subsections: false })).filter((b) => b.lang === 'sh')[index];
  if (block === undefined) throw new Error(`README.md has no sh block under "${heading}" for the website to show.`);
  const lines = block.code.split('\n').map((line) => line.trim()).filter(Boolean);
  if (lines.length === 0) throw new Error(`The sh block under "${heading}" in README.md is empty.`);
  if (lines.some((line) => line.startsWith('#') || line.endsWith('\\'))) {
    throw new Error(`The sh block under "${heading}" has comments or continued lines, so the site can't show it line by line.`);
  }
  return lines;
}

/**
 * The installer run as the README runs it, with skill names or options added, such as
 * `python3 install.py --dry-run`. The README's installer-script block ends with that command and documents
 * adding names and options to it, so the build stops if the block ends any other way: the site
 * never shows an invocation the README has dropped.
 */
export function installerCommand(...args: string[]): string {
  const last = readmeCommandLines(INSTALLER_HEADING).at(-1);
  if (last !== INSTALLER) {
    throw new Error(`README.md's installer-script block should end with "${INSTALLER}" so the site can add skill names and options to it. It ends with "${last}".`);
  }
  return [INSTALLER, ...args].join(' ');
}

const INSTALLER = 'python3 install.py';

/** One agent's own way to install every skill, as commands for a terminal. */
export interface AgentInstall {
  agent: string;
  lines: string[];
  /** Where Get started covers this way. */
  href: string;
  /** What the commands need besides the agent and Git. */
  needs?: string;
}

/**
 * The install commands that need no Python, one entry per agent, taken from the README's section
 * on each. The build stops if a section no longer gives commands for the agent it is shown under.
 */
export function agentInstalls(): AgentInstall[] {
  const plugin = 'Install as a Codex or Copilot plugin';
  const installs = [
    // The README's block for Claude Code is slash commands, which can't be pasted together.
    { agent: 'Claude Code', starts: 'claude ', lines: codeSpans(readmeSentences('From a shell, the same commands are')), href: '/start#plugin' },
    { agent: 'Codex CLI', starts: 'codex ', lines: readmeCommandLines(plugin), href: '/start#codex-copilot' },
    { agent: 'GitHub Copilot CLI', starts: 'copilot ', lines: readmeCommandLines(plugin, 1), href: '/start#codex-copilot' },
    { agent: 'Gemini CLI', starts: 'gemini ', lines: readmeCommandLines('Install with Gemini CLI'), href: '/start#gemini' },
    { agent: 'Antigravity and most others', starts: 'npx ', lines: codeSpans(readmeParagraph(source().readme, '[`npx codepail`]')).slice(0, 1), href: '/start#skills-cli', needs: nodeRequirement() },
  ];
  return installs.map(({ starts, ...install }) => {
    if (install.lines.length === 0 || install.lines.some((line) => !line.startsWith(starts))) {
      throw new Error(`README.md no longer gives "${starts.trim()}" commands where the website reads how to install in ${install.agent}. It found: ${install.lines.join(', ') || 'none'}.`);
    }
    return install;
  });
}

/** The Node.js version the skills CLI and `npx codepail` need, as the README gives it: "Node.js 22.20 or later". */
export function nodeRequirement(): string {
  const section = readmeSection(source().readme, 'Install with the skills CLI', { subsections: false });
  const match = /\bNode\.js \d+(?:\.\d+)* or later\b/.exec(section);
  if (match === null) throw new Error('README.md\'s "Install with the skills CLI" section should say "Node.js <version> or later". The site shows it wherever it gives an npx command.');
  return match[0];
}

const EVERY_SKILL = " --skill '*'";

/**
 * The skills CLI command that installs one skill with the skills it needs, which that CLI doesn't
 * add by itself. It is the README's command for every skill, with names in place of the star.
 */
export function skillsCliCommand(skill: { name: string; installs: readonly string[] }): string {
  const [all = ''] = readmeCommandLines('Install with the skills CLI');
  if (!all.endsWith(EVERY_SKILL)) throw new Error(`README.md's skills CLI command should end with "${EVERY_SKILL.trim()}" so the site can name skills in its place. It is "${all}".`);
  return [all.slice(0, -EVERY_SKILL.length), ...[skill.name, ...skill.installs].map((name) => `--skill ${name}`)].join(' ');
}

/**
 * Sentences of a Markdown file, word for word: `count` of them, from the one that starts with
 * `start`. A page can quote a sentence from the middle of a paragraph, and the build stops if the
 * file no longer says it.
 */
function sentences(file: string, markdown: string, start: string, count: number): string {
  const paragraphs = markdown.replace(/\r\n/g, '\n').replace(/^```[\s\S]*?^```/gm, '').split(/\n\s*\n/).map((p) => p.replace(/\s*\n\s*/g, ' ').trim());
  const found = paragraphs.flatMap((p) => {
    const at = p.indexOf(start);
    return at === 0 || (at > 0 && /[.!?:]\s$/.test(p.slice(0, at))) ? [p.slice(at)] : [];
  });
  if (found.length !== 1) {
    throw new Error(`${file} should have one sentence that starts "${start}", which the website quotes. It has ${found.length}.`);
  }
  const all = (found[0] ?? '').split(/(?<=[.!?])\s+(?=[A-Z`*[(])/);
  if (all.length < count) throw new Error(`${file}: the website quotes ${count} sentences from "${start}", but the paragraph ends sooner.`);
  return all.slice(0, count).join(' ');
}

/** Sentences of the README, word for word (see sentences): one, unless `count` says more. */
export function readmeSentences(start: string, count = 1): string {
  return sentences('README.md', source().readme, start, count);
}

/** README sentences (see readmeSentences) as inline HTML. */
export function readmeSentencesHtml(start: string, count = 1): Promise<string> {
  const { names } = source();
  return renderInline(readmeSentences(start, count), 'README.md', names, { anchors: readmeAnchors });
}

/** Sentences of the contributing guide, word for word (see sentences): one, unless `count` says more. */
export function guideSentences(start: string, count = 1): string {
  return sentences(GUIDE, guide(), start, count);
}

/** Contributing guide sentences as inline HTML. Its in-page links go to the guide on GitHub. */
export function guideSentencesHtml(start: string, count = 1): Promise<string> {
  const { names } = source();
  return renderInline(guideSentences(start, count), GUIDE, names);
}

/**
 * The commands in the contributing guide's first shell block under a heading, one per line,
 * without the comments after them: `python3 -m unittest discover -s tests -v`, not
 * `python3 -m unittest discover -s tests -v   # without PyYAML`.
 */
export function guideCommands(heading: string): string[] {
  const block = codeBlocks(readmeSection(guide(), heading, { subsections: false, file: GUIDE })).find((b) => b.lang === 'sh');
  if (block === undefined) throw new Error(`${GUIDE} has no sh block under "${heading}" for the website to check.`);
  return block.code
    .split('\n')
    .map((line) => line.replace(/\s+#.*$/, '').trim())
    .filter((line) => line !== '' && !line.startsWith('#'));
}
