import { expect, test } from '@playwright/test'

import { SHOTS, expectCleanConsole, settle, watchConsole } from './helpers'

// 种子数据里的演示账号（见 backend/app/core/seed.py）
const DEMO = { username: 'demo', password: 'demo123' }

/**
 * 历史会话与「新对话」的回归用例。
 *
 * 守的是这个已经被用户发现的真实缺陷：点「新对话」会把当前对话
 * **从数据库里物理删除**，而界面上没有任何地方能找回它。
 * 修复前 newConversation 会发 DELETE（见 stores/chat.js 的注释）。
 *
 * 这里必须用真浏览器，因为要验证的是「点一下之后发生了什么」——
 * 单测只能断言 fetch 的调用形态，验证不了按钮真的接上了这个行为。
 *
 * --- 关于「不发真实消息」--- 
 *
 * 这些用例**刻意不通过 UI 发消息**，而是在页面里直接调接口造数据。
 *
 * 原因：CI 的 e2e job 没有配置 DEEPSEEK_API_KEY（也不该配——那等于把
 * 真实 token 花在每次 push 上）。而发一条消息就会真的调 LLM：
 * 没 key 时后端抛 ValueError，前端收到 [ERROR] 帧，用例必然失败。
 *
 * 第一版就是每条用例都真发消息，本地全绿、CI 必红——典型的
 * 「在有资源的地方验证」。改成用 API 造数据后，验证的仍然是
 * 「新对话不删库」「能切回」「能删除」这些真正要守的行为，
 * 只是不依赖模型。
 */
test.describe('AI 客服历史会话', () => {
  test.beforeEach(async ({ page }) => {
    await page.goto('/login')
    await settle(page)
    await page.getByPlaceholder('用户名').fill(DEMO.username)
    await page.getByPlaceholder('密码').fill(DEMO.password)
    await page.locator('.auth-card').getByRole('button', { name: '登录' }).click()
    await expect(page.getByText(DEMO.username).first()).toBeVisible({ timeout: 10_000 })
  })

  /**
   * 在浏览器上下文里直接造一个历史会话（走真实接口、带真实 token）。
   *
   * **不依赖 DEEPSEEK_API_KEY**：服务端在开流之前就先
   * `get_or_create_session()`，并在生成之前把用户消息落库
   * （见 api/ai_chat.py 的 event_stream）。所以即使后面的模型调用失败，
   * 会话与标题也已经写进库了——这正是我们要造的数据。
   *
   * 于是这套用例在两种环境下都能跑：
   * - 有 key 的本地：真的答一轮（几秒）；
   * - 没 key 的 CI：模型调用立刻失败，但会话已经建好，行为验证不受影响。
   *
   * 返回 sessionId，方便调用方直接断言。
   */
  async function seedSession(page, question) {
    return page.evaluate(async (text) => {
      const sessionId = crypto.randomUUID()
      const token = localStorage.getItem('token')
      try {
        await fetch('/api/v1/ai-chat/chat', {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            ...(token ? { Authorization: `Bearer ${token}` } : {}),
          },
          body: JSON.stringify({ session_id: sessionId, message: text }),
        })
      } catch {
        // 网络层失败也无所谓：我们只要服务端落库的那部分
      }
      return sessionId
    }, question)
  }

  test('新对话不会删除已有会话，历史里还能找回来', async ({ page }) => {
    const problems = watchConsole(page)

    await page.goto('/')
    await settle(page)
    await page.getByTestId('ai-chat-fab').click()
    await expect(page.getByTestId('ai-chat-window')).toBeVisible()

    // 1) 造一个真实会话（不经过模型，见 seedSession 的注释）
    const seeded = await seedSession(page, '满多少钱包邮')

    // 2) 点「新对话」
    await page.getByTestId('ai-chat-new').click()
    await settle(page)

    // 对话区应该清空（新会话）
    await expect(page.locator('.chat-msg')).toHaveCount(0)

    // 3) 打开历史，刚才那条应该还在
    await page.getByTestId('ai-chat-history-toggle').click()
    const history = page.getByTestId('ai-chat-history')
    await expect(history).toBeVisible()

    // 关键断言：历史里能找到刚才那段对话（至少一条）
    const items = history.locator('.history-item')
    await expect(items.first()).toBeVisible({ timeout: 10_000 })
    expect(await items.count()).toBeGreaterThan(0)
    // 标题是首条提问的前 20 字
    await expect(history).toContainText('满多少钱包邮')

    await page.screenshot({ path: `${SHOTS}/mall-ai-chat-history.png` })
    expectCleanConsole(problems)
  })

  test('点历史条目能切回去，对话内容恢复', async ({ page }) => {
    const problems = watchConsole(page)

    await page.goto('/')
    await settle(page)
    await page.getByTestId('ai-chat-fab').click()
    await expect(page.getByTestId('ai-chat-window')).toBeVisible()

    await seedSession(page, '退货要几天才能到账')

    // 新对话清空
    await page.getByTestId('ai-chat-new').click()
    await settle(page)
    await expect(page.locator('.chat-msg')).toHaveCount(0)

    // 从历史切回去
    await page.getByTestId('ai-chat-history-toggle').click()
    const item = page.getByTestId('ai-chat-history').locator('.history-item').first()
    await expect(item).toBeVisible({ timeout: 10_000 })
    await item.click()
    await settle(page)

    // 历史内容恢复：用户消息应包含刚才的问题
    await expect(page.locator('.chat-msg.user .msg-bubble').first())
      .toContainText('退货要几天才能到账', { timeout: 10_000 })

    expectCleanConsole(problems)
  })

  test('删除会话需要确认，确认后从列表消失', async ({ page }) => {
    const problems = watchConsole(page)

    await page.goto('/')
    await settle(page)
    await page.getByTestId('ai-chat-fab').click()
    await expect(page.getByTestId('ai-chat-window')).toBeVisible()

    // 造一个会话（不经过模型）
    await seedSession(page, '怎么转人工客服')

    await page.getByTestId('ai-chat-new').click()
    await settle(page)

    await page.getByTestId('ai-chat-history-toggle').click()
    const history = page.getByTestId('ai-chat-history')
    await expect(history.locator('.history-item').first()).toBeVisible({ timeout: 10_000 })

    const before = await history.locator('.history-item').count()
    expect(before).toBeGreaterThan(0)

    // 点删除 → 必须弹确认框（删除是显式动作，不能一点就没）
    await history.locator('.history-item').first().locator('.history-del').click()
    await expect(page.getByText('删除后这条对话无法恢复')).toBeVisible()

    // 先点取消：什么都不该变
    await page.getByRole('button', { name: '取消' }).click()
    await settle(page)
    await expect(history.locator('.history-item')).toHaveCount(before)

    // 再点删除并确认
    await history.locator('.history-item').first().locator('.history-del').click()
    await page.getByRole('button', { name: '删除' }).click()
    await settle(page)

    await expect(history.locator('.history-item')).toHaveCount(before - 1)

    expectCleanConsole(problems)
  })
})

/**
 * 布局回归：历史面板展开后，输入框必须仍在客服窗内。
 *
 * 这个缺陷我做这版时自己就写出来过一次：el-card 内部还有一层
 * .el-card__body 才是真正的 flex 容器，它默认 min-height: auto，
 * 拒绝收缩到内容以下。历史面板一展开，对话区不让位，就把输入框顶到了
 * 窗口外（实测 y=900.78，窗口底边 876）——用户「一打开历史就发不了消息」。
 *
 * 纯看截图不容易发现（面板本身渲染得很正常），只有量几何位置才看得见。
 * 所以这条用例断言的是**数字**，不是「元素存在」。
 */
test('历史面板展开后输入框仍在客服窗内', async ({ page }) => {
  // 必须先登录：未登录时后端返回空列表，历史面板只有一行「还没有历史会话」，
  // 高度几十像素，根本压不到对话区——那样即使 CSS 是坏的，这条用例也会绿。
  // 这是我自己踩过的坑：第一版没登录，变异验证时发现「拆掉修复它照样通过」。
  await page.goto('/login')
  await settle(page)
  await page.getByPlaceholder('用户名').fill(DEMO.username)
  await page.getByPlaceholder('密码').fill(DEMO.password)
  await page.locator('.auth-card').getByRole('button', { name: '登录' }).click()
  await expect(page.getByText(DEMO.username).first()).toBeVisible({ timeout: 10_000 })

  await page.goto('/')
  await settle(page)
  await page.getByTestId('ai-chat-fab').click()
  await expect(page.getByTestId('ai-chat-window')).toBeVisible()

  await page.getByTestId('ai-chat-history-toggle').click()
  await expect(page.getByTestId('ai-chat-history')).toBeVisible()

  // 历史面板必须真的撑满了它的上限高度，否则下面的断言毫无意义
  const historyBox = await page.getByTestId('ai-chat-history').boundingBox()
  expect(historyBox.height).toBeGreaterThan(150)

  const windowBox = await page.getByTestId('ai-chat-window').boundingBox()
  const inputBox = await page.locator('.chat-input').boundingBox()

  expect(inputBox).not.toBeNull()
  // 输入框底边不能越过窗口底边（留 1px 容差给亚像素取整）
  expect(inputBox.y + inputBox.height).toBeLessThanOrEqual(
    windowBox.y + windowBox.height + 1
  )
  // 输入框必须在视口里（否则等于点不到）
  const viewport = page.viewportSize()
  expect(inputBox.y + inputBox.height).toBeLessThanOrEqual(viewport.height)

  // 输入框要真的能用，而不只是「几何上在里面」
  await expect(page.getByPlaceholder(/输入你的问题/)).toBeVisible()
})
