// Executed by ego-browser nodejs. The worker supplies job and snapshotPath.
const fs = await import("node:fs/promises");
const space = await taskSpace(job.space ?? ("宠析试采 " + job.request_id));
console.log("ego-browser task space", space.spaceId);
const page = space.page("p1");
await page.goto("https://www.douyin.com/search/" + encodeURIComponent(job.term));
const cardSelector = '[id^="waterfall_item_"] .search-result-card';
await page.waitForSelector(cardSelector, {state: "visible", timeout: 30000});
const id = await page.evaluate(selector => {
  const card = document.querySelector(selector);
  return card.closest('[id^="waterfall_item_"]').id.replace("waterfall_item_", "");
}, cardSelector);
if (!/^\d+$/.test(id)) throw new Error("搜索结果缺少真实帖子 ID");
await page.click("#waterfall_item_" + id + " .search-result-card");
await page.waitForFunction(id => new URL(location.href).searchParams.get("modal_id") === id,
                           id, {timeout: 15000});
const active = '[data-e2e="feed-active-video"]';
await page.waitForSelector(active + ' [data-e2e="video-desc"]', {state: "visible"});
const title = await page.evaluate(s => document.querySelector(s)?.innerText.trim(),
                                  active + ' [data-e2e="video-desc"]');
if (!title) throw new Error("帖子正文尚未显示");
const tip = await page.evaluate(() => [...document.querySelectorAll("button")].some(
  el => el.innerText.trim() === "我知道了" && el.getBoundingClientRect().width > 0));
if (tip) await page.click('text="我知道了"');
await page.click(active + ' [data-e2e="feed-comment-icon"]');
const commentsSelector = '[data-e2e="comment-list"] [data-e2e="comment-item"] .sU2yAQQU';
await page.waitForSelector(commentsSelector, {state: "visible", timeout: 20000});
const comments = await page.evaluate(selector => [...document.querySelectorAll(selector)]
  .filter(el => el.getBoundingClientRect().width > 0)
  .map(el => el.innerText.trim()).filter(Boolean).slice(0, 3), commentsSelector);
if (!comments.length) throw new Error("未读到可核对的评论，保留任务待恢复");
await fs.writeFile(snapshotPath + ".tmp", JSON.stringify({id, title, comments, term:job.term}),
                   {mode: 0o600});
await fs.rename(snapshotPath + ".tmp", snapshotPath);
console.log(JSON.stringify({space:space.spaceId, posts:1, comments:comments.length}));
