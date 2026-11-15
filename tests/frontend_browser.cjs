// Run against tests/run.py --serve-web-fixture and its separate NiceGUI process.
const {chromium} = require('playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const gui = process.env.MEMORY_GUI_TEST_URL || 'http://127.0.0.1:18772';
const api = process.env.MEMORY_API_TEST_URL || 'http://127.0.0.1:18771';
const output = path.join(__dirname, '../output/playwright');

(async () => {
  fs.mkdirSync(output, {recursive: true});
  const browser = await chromium.launch({channel: 'msedge', headless: true});
  const errors = [];
  try {
    const context = await browser.newContext({viewport: {width:1440,height:1000}});
    const page = await context.newPage();
    page.on('pageerror', error => errors.push(String(error)));
    await page.goto(gui);
    await page.getByText(/已连接 ·/).waitFor();
    await page.locator('.result-item').first().waitFor();

    await page.getByRole('button', {name:'事实', exact:true}).click();
    await page.locator('.result-item').filter({hasText:'已确认的部署约定'}).waitFor();
    await page.locator('.new-button').click();
    await page.getByRole('listitem').filter({hasText:'新增事实'}).click();
    let dialog = page.getByRole('dialog');
    const title = '网页验收事实 ' + Date.now();
    await dialog.getByLabel('标题', {exact:true}).fill(title);
    await dialog.getByLabel('简短摘要', {exact:true}).fill('通过网页创建');
    await dialog.getByLabel('详细内容', {exact:true}).fill('保留草稿并验证冲突处理。');
    await dialog.getByRole('button', {name:'保存', exact:true}).click();
    await dialog.waitFor({state:'hidden'});
    await page.locator('.detail-title').filter({hasText:title}).waitFor();
    const recordId = await page.locator('.detail-pane > .record-id').innerText();
    await page.getByRole('button', {name:'编辑', exact:true}).click();
    dialog = page.getByRole('dialog');
    await dialog.getByLabel('标题', {exact:true}).fill('保留中的网页草稿');
    const concurrent = await fetch(api + '/api/v1/memories/' + recordId, {
      method:'PATCH', headers:{'Content-Type':'application/json'}, body:JSON.stringify({changes:{title:'Agent 的新标题'}}),
    });
    assert.equal(concurrent.status, 200);
    await dialog.getByRole('button', {name:'保存', exact:true}).click();
    await dialog.getByText(/记录已被其他操作更新/).waitFor();
    assert.equal(await dialog.getByLabel('标题', {exact:true}).inputValue(), '保留中的网页草稿');
    await dialog.getByRole('link', {name:'在新标签页查看最新记录'}).waitFor();
    await dialog.getByRole('button', {name:'取消', exact:true}).click();
    await page.getByRole('button', {name:'编辑', exact:true}).click();
    dialog = page.getByRole('dialog');
    assert.equal(await dialog.getByLabel('标题', {exact:true}).inputValue(), 'Agent 的新标题');
    await dialog.getByLabel('标题', {exact:true}).fill('网页更新成功');
    await dialog.getByRole('button', {name:'保存', exact:true}).click();
    await dialog.waitFor({state:'hidden'});
    await page.locator('.detail-title').filter({hasText:'网页更新成功'}).waitFor();
    await page.getByRole('button', {name:'删除记忆', exact:true}).click();
    await page.getByRole('dialog').getByRole('button', {name:'确认删除', exact:true}).click();
    await page.getByRole('dialog').waitFor({state:'hidden'});
    assert.equal((await fetch(api + '/api/v1/memories/' + recordId)).status, 404);

    await page.getByRole('button', {name:'搜索', exact:true}).click();
    await page.getByPlaceholder('用一句话查找记忆').fill('HTTP 原始消息');
    await page.getByRole('button', {name:'查询', exact:true}).click();
    await page.getByText('搜索结果', {exact:true}).waitFor();
    await page.locator('.result-item').filter({hasText:'讨论 HTTP 接口与原始消息读取'}).click();
    await page.getByText('命中消息上下文', {exact:true}).waitFor();
    assert.ok(await page.locator('.message-hit').count() > 0);
    await page.getByRole('button', {name:'查看全文', exact:true}).click();
    await page.locator('.context-bar').waitFor({state:'hidden'});
    await page.getByText('1–40 / 85 条', {exact:true}).waitFor();
    await page.getByRole('button', {name:'后一段', exact:true}).waitFor();
    await page.getByRole('button', {name:'后一段', exact:true}).click();
    try {
      await page.getByText('41–80 / 85 条', {exact:true}).waitFor({timeout:5000});
    } catch (error) {
      console.error((await page.locator('.detail-pane').innerText()).slice(-1000));
      await page.screenshot({path:path.join(output,'memory-failure.png'),fullPage:true});
      throw error;
    }

    const chatId = await page.locator('.detail-pane > .record-id').innerText();
    const original = await (await fetch(api + '/api/v1/memories/' + chatId + '?full_dialogue=true')).json();
    await page.getByRole('button', {name:'编辑', exact:true}).click();
    dialog = page.getByRole('dialog');
    await dialog.getByLabel('消息正文', {exact:true}).first().fill('通过网页修改的原始正文');
    await dialog.getByRole('button', {name:'保存', exact:true}).click();
    await dialog.waitFor({state:'hidden'});
    const edited = await (await fetch(api + '/api/v1/memories/' + chatId + '?full_dialogue=true')).json();
    assert.equal(edited.record.raw_dialogue.messages[0].content, '通过网页修改的原始正文');
    assert.deepEqual(edited.record.raw_dialogue.metadata, original.record.raw_dialogue.metadata);
    assert.deepEqual(edited.record.raw_dialogue.messages[0].metadata, original.record.raw_dialogue.messages[0].metadata);
    assert.equal(edited.record.raw_dialogue.messages[0].message_id, original.record.raw_dialogue.messages[0].message_id);

    const second = await context.newPage();
    await second.goto(gui);
    await second.getByPlaceholder('用一句话查找记忆').fill('另一个标签页');
    assert.equal(await page.getByPlaceholder('用一句话查找记忆').inputValue(), 'HTTP 原始消息');
    await second.close();
    await page.screenshot({path:path.join(output, 'memory-desktop.png'), fullPage:true});
    for (const width of [760,390,320]) {
      await page.setViewportSize({width,height:950});
      const dimensions = await page.evaluate(() => ({width:document.documentElement.clientWidth, scroll:document.documentElement.scrollWidth}));
      assert.ok(dimensions.scroll <= dimensions.width + 1, JSON.stringify({width,dimensions}));
    }
    await page.screenshot({path:path.join(output, 'memory-mobile.png'), fullPage:true});
    await page.getByRole('button', {name:'项目', exact:true}).click();
    await page.locator('.result-item').filter({hasText:'长期记忆系统'}).click();
    await page.getByRole('button', {name:'查看项目记录', exact:true}).click();
    await page.locator('.result-item').filter({hasText:'完成消息存储迁移'}).waitFor();
    assert.deepEqual(errors, []);
    console.log(JSON.stringify({passed:true,flows:['create','edit','conflict-draft','delete','search-anchors','full-dialogue','message-metadata','tab-isolation','project-records'], widths:[1440,760,390,320],pageErrors:errors}));
  } finally {
    await browser.close();
  }
})().catch(error => {console.error(error); process.exit(1);});
