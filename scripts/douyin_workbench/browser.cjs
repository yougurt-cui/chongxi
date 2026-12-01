// Private local bridge. The attended desktop owns the profile. No profile data leaves it.
const { chromium } = require(process.env.DY_PLAYWRIGHT || 'playwright');
const net = require('node:net');
const fs = require('node:fs/promises');
const path = require('node:path');

const dir = process.env.RUNTIME_DIRECTORY;
const item = '[data-e2e="comment-item"]';
const list = '[data-e2e="comment-list"]';
const homepage = 'https://www.douyin.com/';
const timeout = { timeout: 15000 };
let gatePage;

async function gated(p) {
  return p.evaluate(() => /验证码中间页|安全验证/.test(document.title) ||
    /请完成下列验证|请完成安全验证|访问过于频繁|登录后即可查看/.test(document.body?.innerText || '') ||
    [...document.querySelectorAll('iframe')].some(e => /captcha|verifycenter/i.test(e.src) && e.getBoundingClientRect().height>0));
}

async function account(home) {
  if (gatePage && !gatePage.isClosed() && await gated(gatePage)) return 'verification';
  if (await gated(home)) return 'verification';
  const signedIn = await home.evaluate(() => location.hostname === 'www.douyin.com' &&
    [...document.querySelectorAll('a[href*="/user/self"] img')].some(e=>e.getBoundingClientRect().height>0));
  return signedIn ? 'ready' : 'login';
}

async function search(p, term, limit) {
  await p.goto(homepage+'search/'+encodeURIComponent(term), {waitUntil:'domcontentloaded'});
  const cards = '[id^="waterfall_item_"] .search-result-card';
  await p.locator(cards).first().waitFor(timeout);
  const ids = await p.locator(cards).evaluateAll(nodes => [...new Set(nodes
    .filter(n => /(?:^|\n)@[^\n]+/.test(n.innerText))
    .map(n=>n.closest('[id^="waterfall_item_"]').id.slice('waterfall_item_'.length)).filter(id=>/^\d+$/.test(id)))]);
  if (!ids.length) throw Error('没有读取到可验证的帖子标识');
  return ids.slice(0,limit);
}

async function post(p, id, limit) {
  await p.goto(homepage+'video/'+id,{waitUntil:'domcontentloaded'});
  const title = (await p.locator('[data-e2e="detail-video-info"] h1').first().innerText(timeout)).trim();
  if (!title || new URL(p.url()).pathname !== '/video/'+id) throw Error('帖子详情不匹配');
  const published = await p.locator('[data-e2e="detail-video-publish-time"]').evaluateAll(nodes =>
    nodes[0]?.innerText.match(/\d{4}-\d\d-\d\d(?: \d\d:\d\d)?/)?.[0] || '');
  await p.locator(list).first().scrollIntoViewIfNeeded(timeout);
  const comments = new Map();
  let partial=false;
  for(let window=0; window<25; window++) {
    await p.waitForFunction(({list,item}) => document.querySelector(list+' '+item) ||
      document.querySelector(list)?.innerText.includes('暂无评论'),{list,item},timeout);
    const frame=await p.locator(list).first().evaluate((el,sel)=>{
      const nodes=[...el.querySelectorAll(sel)].filter(n=>!n.parentElement.closest(sel));
      return {empty:!nodes.length && el.innerText.includes('暂无评论'), comments:nodes.map(n=>({
        id:n.querySelector('[id^="tooltip_"]')?.id.match(/^tooltip_(\d+)$/)?.[1],
        text:n.querySelector('.Sh1Da424,.sU2yAQQU')?.innerText.trim()
      })), end:/没有更多评论|暂时没有更多评论/.test(el.innerText)};
    },item);
    if (frame.empty && !comments.size) return {id,title,published,comments:[],empty_confirmed:true};
    for(const row of frame.comments) {
      if(row.id && row.text) comments.set(row.id,row);
      else partial=true;
    }
    if(!comments.size) throw Error('未确认评论结构');
    if(comments.size>=limit || frame.end) break;
    const last=await p.locator(list+' '+item).last().evaluate(el=>{
      el.scrollIntoView({block:'end'});return el.querySelector('[id^="tooltip_"]')?.id;
    });
    try {
      await p.waitForFunction(({sel,last})=>{
        const rows=document.querySelectorAll(sel);
        return rows.length && rows[rows.length-1].querySelector('[id^="tooltip_"]')?.id!==last;
      },{sel:list+' '+item,last},{timeout:2200});
    } catch { partial=true; break; }
  }
  return {id,title,published,comments:[...comments.values()].slice(0,limit),partial};
}

async function main() {
  const ctx=await chromium.launchPersistentContext(process.env.DY_PROFILE || path.join(dir,'profile'),{
    executablePath:process.env.DY_BROWSER_BIN || '/usr/bin/google-chrome',headless:false,chromiumSandbox:true,
    viewport:null,locale:'zh-CN',args:['--start-maximized','--disable-dev-shm-usage']});
  const home=ctx.pages()[0] || await ctx.newPage();
  await home.goto(homepage,{waitUntil:'domcontentloaded'});
  let active=0;
  async function dispatch(q) {
    if(q.action==='status') return await account(home);
    if(q.action==='login') {
      const target=gatePage && !gatePage.isClosed() && await gated(gatePage) ? gatePage : home;
      await target.bringToFront();
      if(target===home && await account(home)==='login'){
        const button=home.getByText('登录',{exact:true}).last();
        if(await button.isVisible()) await button.click({timeout:3000}).catch(()=>{});
      }
      return await account(home);
    }
    if(await account(home)!=='ready') throw Error('需要本人登录或验证');
    if(active>=2) throw Error('浏览器忙');
    if(q.action==='search' && !(typeof q.term==='string' && q.term.length>0 && q.term.length<=255)) throw Error('无效检索词');
    if(q.action==='post' && !/^\d{1,64}$/.test(q.id)) throw Error('无效帖子');
    if(!['search','post'].includes(q.action)) throw Error('无效操作');
    active++;
    let p;
    try {
      p=await ctx.newPage();
      return q.action==='search' ? await search(p,q.term,10) : await post(p,q.id,200);
    } catch(error) {
      if(p && await gated(p).catch(()=>false)) {
        if(!gatePage || gatePage.isClosed() || !await gated(gatePage).catch(()=>false)) gatePage=p;
        throw Error('平台要求本人验证，请打开登录窗口');
      }
      throw error;
    } finally {
      active--;if(p && p!==gatePage) await p.close().catch(()=>{});
    }
  }
  const socket=path.join(dir,'worker.sock');
  const server=net.createServer(conn=>{
    conn.setEncoding('utf8');let input='';let accepted=false;
    conn.on('error',()=>{});
    conn.on('data',async chunk=>{
      input+=chunk;if(input.length>4096){conn.destroy();return;}
      if(accepted || !input.includes('\n'))return;
      accepted=true;
      try{const result=await dispatch(JSON.parse(input));conn.end(JSON.stringify({result})+'\n');}
      catch(e){conn.end(JSON.stringify({error:String(e.message).split('\n')[0].slice(0,200)})+'\n');}
    });
  });
  await fs.rm(socket,{force:true});
  server.listen(socket,()=>fs.chmod(socket,0o600));
}
main().catch(e=>{console.error(e.message);process.exit(1);});
