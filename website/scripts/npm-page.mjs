/**
 * npmjs.com answers every automated request with 403, so a package's page is checked at npm's
 * registry instead. The address of the latest version answers 404 when the package never existed
 * and when it was unpublished; the package's own address still answers 200 after an unpublish.
 */
const NPM_PAGE = /^https:\/\/www\.npmjs\.com\/package\/((?:@[^/?#]+\/)?[^/?#]+)\/?$/;

/** The address to fetch to check a link: the registry's for a package's page on npm, or the link itself. */
export function fetched(url) {
  const name = NPM_PAGE.exec(url)?.[1];
  return name === undefined ? url : `https://registry.npmjs.org/${name.replace('/', '%2F')}/latest`;
}
