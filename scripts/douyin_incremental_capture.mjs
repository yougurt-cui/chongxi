// The local worker supplies job, limits and destination. Only public rendered pages are read.
const fs = await import("node:fs/promises");
const space = await taskSpace(spaceName);
const page = space.page("p1");
const listSelector = '[data-e2e="comment-list"]';
const itemSelector = '[data-e2e="comment-item"]';
const capture = {kind:job.kind, target:job.target, posts:[], candidates:[]};
if (job.kind === "term") {
  await page.goto("https://www.douyin.com/search/" + encodeURIComponent(job.term));
  const selector = '[id^="waterfall_item_"] .search-result-card';
  await page.waitForSelector(selector, {state:"visible", timeout:25000});
  capture.candidates = await page.evaluate(s => [...new Set([...document.querySelectorAll(s)]
    .filter(x => /(?:^|\n)@[^\n]+/.test(x.innerText) && !/^(生成回答|相关搜索)/.test(x.innerText))
    .map(x => x.closest('[id^="waterfall_item_"]').id.slice("waterfall_item_".length))
    .filter(x => /^\d+$/.test(x)))], selector);
  if (!capture.candidates.length) throw new Error("未能读取搜索结果标识");
} else {
  capture.candidates = [job.target];
}
const seen = new Set(job.seen);
const ids = capture.candidates.filter(x => !seen.has(x)).slice(0,limits.posts);
capture.status = ids.length ? "observed" : "known_window";
for (const id of ids) {
  await page.goto("https://www.douyin.com/video/" + id);
  await page.waitForSelector('[data-e2e="detail-video-info"] h1', {state:"attached",timeout:18000});
  const meta = await page.evaluate(() => ({
    path:location.pathname, title:document.querySelector('[data-e2e="detail-video-info"] h1')?.innerText.trim(),
    published:document.querySelector('[data-e2e="detail-video-publish-time"]')?.innerText.match(/\d{4}-\d\d-\d\d(?: \d\d:\d\d)?/)?.[0] ?? ""
  }));
  if (meta.path.split("/").filter(Boolean).pop() !== id || !meta.title) throw new Error("详情页与目标不符");
  await page.waitForSelector(listSelector, {state:"attached",timeout:15000});
  const list = await page.evaluate(s => document.querySelector(s)?.getBoundingClientRect().top,listSelector);
  if (list > 600) await page.evaluate(s => document.querySelector(s).scrollIntoView({block:"start"}),listSelector);
  const emptyText = "暂无评论";
  await page.waitForFunction(({sel,empty}) => document.querySelector(sel) ||
      document.querySelector('[data-e2e="comment-list"]')?.innerText.includes(empty),
      {sel:listSelector+" "+itemSelector, empty:emptyText}, {timeout:15000});
  const byId = new Map();
  let empty = false;
  let partial = false;
  // The site ranks comments. This is a bounded observation window, not an exhaustive cursor.
  for (let window = 0; window < 3; window++) {
    const result = await page.evaluate(({listSelector,itemSelector,emptyText}) => {
      const list = document.querySelector(listSelector);
      const items = [...list.querySelectorAll(itemSelector)].filter(e => !e.parentElement.closest(itemSelector));
      const comments = items.map(item => {
        const id = item.querySelector('[id^="tooltip_"]')?.id.match(/^tooltip_(\d+)$/)?.[1];
        const text = item.querySelector(".Sh1Da424,.sU2yAQQU")?.innerText.trim();
        return {id,text};
      }).filter(x => x.id && x.text);
      return {comments, empty:!items.length && list.innerText.includes(emptyText),count:items.length};
    },{listSelector,itemSelector,emptyText});
    if (result.count && !result.comments.length) throw new Error("评论结构变化，未取得可验证标识");
    partial ||= result.comments.length < result.count;
    empty = result.empty;
    for (const item of result.comments) byId.set(item.id,item);
    if (byId.size >= limits.comments || empty || window === 2 || !result.count) break;
    await page.evaluate(s => [...document.querySelectorAll(s)].at(-1)?.scrollIntoView({block:"end"}),listSelector+" "+itemSelector);
    try {
      await page.waitForFunction(({s,n}) => [...document.querySelectorAll(s)].filter(e=>!e.parentElement.closest('[data-e2e="comment-item"]')).length>n,
        {s:listSelector+" "+itemSelector,n:result.count},{timeout:1800});
    } catch { break; }
  }
  if (!empty && !byId.size) throw new Error("未确认评论状态");
  capture.posts.push({id,title:meta.title,published:meta.published,comments:[...byId.values()].slice(0,limits.comments),empty_confirmed:empty,partial});
}
await fs.writeFile(destination+".part",JSON.stringify(capture),{mode:0o600});
await fs.rename(destination+".part", destination);
