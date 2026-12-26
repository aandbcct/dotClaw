import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { text } from "node:stream/consumers";

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.PLAYWRIGHT_PACKAGE || "playwright");
const keyword = JSON.parse(await text(process.stdin));
const html = await readFile(new URL("./results.html", import.meta.url), "utf8");
const browser = await chromium.launch({
  headless: true,
  executablePath: process.env.CHROME_PATH || "C:/Program Files/Google/Chrome/Application/chrome.exe",
});

const results = new Map();
try {
  const context = await browser.newContext({ offline: true, serviceWorkers: "block" });
  try {
    await context.route("**/*", route => route.abort());
    const page = await context.newPage();
    await page.setContent(html);
    await page.getByRole("searchbox").fill(keyword);
    await page.getByRole("button", { name: "筛选" }).click();
    const next = page.getByRole("button", { name: "下一页" });
    for (let number = 1; number <= 2; number++) {
      // 页码在本次渲染完成后才更新，无结果时也能等待同一信号。
      const list = page.locator(`#results[data-page="${number}"]`);
      await list.waitFor({ state: "attached" });
      const rows = await list.locator("a").evaluateAll(links =>
        links.map(link => ({ title: link.innerText, url: link.href })),
      );
      for (const row of rows) {
        if (!results.has(row.url)) results.set(row.url, { ...row, page: number });
      }
      if (number === 2 || await next.isDisabled()) break;
      await next.click();
    }
  } finally {
    await context.close();
  }
} finally {
  await browser.close();
}
process.stdout.write(JSON.stringify([...results.values()]));
