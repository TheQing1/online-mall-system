<template>
  <div class="ai-chatbot">
    <!-- data-testid 是给 e2e 用的稳定锚点。此前用例靠
         `.chat-trigger, .ai-chat-trigger, button:has(.el-icon)` 定位，两个类都不存在，
         最后命中 Navbar 的搜索按钮，于是「点开了 AI 客服」的用例其实什么都没点开。 -->
    <div
      class="chat-fab"
      data-testid="ai-chat-fab"
      @click="chat.toggle()"
      v-if="!chat.isOpen"
    >
      <el-icon :size="24"><ChatDotRound /></el-icon>
    </div>

    <el-card class="chat-window" data-testid="ai-chat-window" v-if="chat.isOpen" shadow="always">
      <template #header>
        <div class="chat-header">
          <span>🛎️ AI 智能客服</span>
          <div class="chat-actions">
            <el-button
              link
              size="small"
              data-testid="ai-chat-history-toggle"
              @click="toggleHistory"
            >
              <el-icon><Clock /></el-icon>
              历史
            </el-button>
            <el-button link size="small" data-testid="ai-chat-new" @click="startNew">
              新对话
            </el-button>
            <el-button :icon="Close" circle size="small" @click="chat.close()" />
          </div>
        </div>
      </template>

      <!-- 历史会话区：默认收起，点「历史」展开。
           刻意不用 el-drawer：客服窗本身已经是悬浮层，再叠一层抽屉
           会出现「遮罩盖住客服窗、点头像什么也点不到」的问题。 -->
      <div v-if="historyOpen" class="chat-history" data-testid="ai-chat-history">
        <div v-if="chat.sessionsLoading" class="history-empty">加载中…</div>
        <div v-else-if="!chat.sessions.length" class="history-empty">
          还没有历史会话。<br />登录后聊过的对话会出现在这里。
        </div>
        <div
          v-for="item in chat.sessions"
          :key="item.id"
          :class="['history-item', { active: item.id === chat.sessionId }]"
          :data-testid="`ai-chat-session-${item.id}`"
          @click="openSession(item)"
        >
          <div class="history-main">
            <div class="history-title">{{ item.title }}</div>
            <div class="history-preview">{{ item.preview || '（无内容）' }}</div>
          </div>
          <el-button
            link
            type="danger"
            size="small"
            class="history-del"
            :data-testid="`ai-chat-delete-${item.id}`"
            @click.stop="removeSession(item)"
          >
            <el-icon><Delete /></el-icon>
          </el-button>
        </div>
      </div>

      <div class="chat-messages" ref="msgContainer">
        <div v-if="!chat.messages.length" class="chat-empty">
          <p>你好！我是商城 AI 客服，可以回答退换货、配送、支付等常见问题。</p>
          <div class="quick-questions">
            <el-tag
              v-for="q in quickQuestions"
              :key="q"
              class="quick-tag"
              @click="ask(q)"
            >
              {{ q }}
            </el-tag>
          </div>
        </div>
        <div v-for="(msg, i) in chat.messages" :key="i" :class="['chat-msg', msg.role]">
          <div class="msg-bubble">
            <span style="white-space: pre-wrap">{{ msg.content }}</span>
            <div v-if="msg.products?.length" class="product-list">
              <div
                v-for="p in msg.products"
                :key="p.id"
                class="product-chip"
                @click="$router.push(`/product/${p.id}`)"
              >
                <img :src="p.image || '/placeholder.png'" class="product-img" />
                <div class="product-info">
                  <div class="product-name">{{ p.name }}</div>
                  <div class="product-price">¥{{ p.price }} · 已售 {{ p.sales }}</div>
                </div>
              </div>
            </div>
          </div>
          <div
            v-if="chat.isTyping && i === chat.messages.length - 1 && !msg.content && !msg.products?.length"
            class="typing-dots"
          >
            <span></span><span></span><span></span>
          </div>
        </div>
      </div>

      <div class="chat-input">
        <el-input
          v-model="inputText"
          placeholder="输入你的问题，如：怎么申请退款？"
          @keyup.enter="send"
          :disabled="chat.isTyping"
        >
          <template #append>
            <el-button @click="send" :disabled="chat.isTyping || !inputText.trim()" type="primary">
              发送
            </el-button>
          </template>
        </el-input>
      </div>
    </el-card>
  </div>
</template>

<script setup>
import { ref, watch, nextTick } from 'vue'
import { ChatDotRound, Close, Clock, Delete } from '@element-plus/icons-vue'
import { ElMessageBox, ElMessage } from 'element-plus'
import { useChatStore } from '@/stores/chat'

const chat = useChatStore()
const inputText = ref('')
const msgContainer = ref(null)
const historyOpen = ref(false)

const quickQuestions = [
  '怎么申请退款？',
  '多久能送到？',
  '有什么手机推荐？',
  '怎么转人工客服？',
]

async function toggleHistory() {
  historyOpen.value = !historyOpen.value
  if (historyOpen.value) await chat.loadSessions(true)
}

async function startNew() {
  // 只切换，不删除。删除是下面那个显式的删除按钮才做的事。
  await chat.newConversation()
  historyOpen.value = false
}

async function openSession(item) {
  await chat.switchSession(item.id)
  historyOpen.value = false
}

async function removeSession(item) {
  try {
    await ElMessageBox.confirm(
      `删除后这条对话无法恢复，确定删除「${item.title}」吗？`,
      '删除对话',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' }
    )
  } catch {
    return // 用户取消
  }
  try {
    await chat.deleteSession(item.id)
    ElMessage.success('已删除')
  } catch {
    ElMessage.error('删除失败，请稍后重试')
  }
}

async function ask(q) {
  inputText.value = q
  await send()
}

async function send() {
  if (!inputText.value.trim() || chat.isTyping) return
  const text = inputText.value
  inputText.value = ''
  await chat.sendMessage(text)
  scrollToBottom()
}

watch(
  () => chat.messages.length + chat.messages.at(-1)?.content.length,
  () => nextTick(scrollToBottom)
)

function scrollToBottom() {
  if (msgContainer.value) {
    msgContainer.value.scrollTop = msgContainer.value.scrollHeight
  }
}
</script>

<style scoped>
.ai-chatbot { position: fixed; bottom: 24px; right: 24px; z-index: 1000; }
.chat-fab {
  width: 56px; height: 56px; border-radius: 50%;
  background: #409eff; color: #fff; display: flex;
  align-items: center; justify-content: center;
  cursor: pointer; box-shadow: 0 4px 12px rgba(0,0,0,0.2);
  transition: transform 0.2s;
}
.chat-fab:hover { transform: scale(1.1); }
/* 尺寸用 min() 而不是写死 400x560：在 375px 宽的手机上，写死的 400px
   会直接横向溢出屏幕，整个客服窗有一截在视口外，连关闭按钮都点不到。
   min() 让它在窄屏自动收缩成「屏幕宽 - 两侧留白」，大屏仍然是 400x560。 */
.chat-window {
  width: min(400px, calc(100vw - 32px));
  height: min(560px, calc(100vh - 100px));
  display: flex; flex-direction: column;
}

/* Element Plus 的 el-card 会在 .chat-window 里再套一层 .el-card__body，
   而**真正承载 flex 子项的是这一层**，不是 .chat-window 本身。
   它默认 min-height: auto，内容撑多高它就长多高——历史面板展开后
   「历史 240 + 对话 255 + 输入 32」超出了可用高度，多出来的部分被
   .chat-window 的 overflow: hidden 裁掉，输入框直接跑到窗口外
   （实测 y=900.78，而窗口底边在 876）。

   两处缺一不可：
   - 让 __body 成为 flex 列容器并占据剩余高度；
   - 给 __body 和内部的对话区都写 min-height: 0，
     否则它们拒绝收缩到内容以下，还是会把输入框顶出去。 */
.chat-window :deep(.el-card__body) {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  padding: 12px;
  overflow: hidden;
}
.chat-header { display: flex; justify-content: space-between; align-items: center; }
.chat-actions { display: flex; align-items: center; gap: 2px; }

/* 历史会话区。限高 + 滚动，避免会话多了把对话区挤没。
   与 .chat-messages 是两个独立的滚动容器：历史是「浏览」，对话是「阅读」，
   混在一起会让滚动位置互相干扰。 */
.chat-history {
  border-bottom: 1px solid #ebeef5;
  max-height: 240px;
  overflow-y: auto;
  padding: 6px 0;
  background: #fafafa;
}
.history-empty {
  padding: 16px 12px;
  text-align: center;
  color: #909399;
  font-size: 12px;
  line-height: 1.8;
}
.history-item {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 7px 12px;
  cursor: pointer;
  border-left: 3px solid transparent;
}
.history-item:hover { background: #eef5ff; }
.history-item.active {
  background: #e6f0ff;
  border-left-color: #409eff;
}
.history-main { min-width: 0; flex: 1; }
.history-title {
  font-size: 13px;
  color: #303133;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.history-preview {
  font-size: 12px;
  color: #909399;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  margin-top: 2px;
}
/* 删除按钮平时淡一点，hover 才明显：避免整列红叉很吵，又要保证能找到 */
.history-del { opacity: 0.45; flex-shrink: 0; }
.history-item:hover .history-del { opacity: 1; }

/* min-height: 0 是必须的，不是可选的。
   flex 子项的默认 min-height 是 auto，意味着它**不会收缩到比内容还小**。
   历史面板一展开，对话区本该让出 240px 高度，但它拒绝收缩，
   于是把输入框整个顶出了视口——实测输入框 y=900.78，而视口高度只有 900，
   用户点不到输入框，等于「一打开历史就不能发消息了」。
   桌面端 560px 高的窗体上就会发生，和移动端无关。 */
.chat-messages { flex: 1; min-height: 0; overflow-y: auto; padding: 8px 0; }
.chat-empty { text-align: center; color: #666; padding: 30px 10px; font-size: 13px; line-height: 1.8; }
.quick-questions { display: flex; flex-direction: column; gap: 8px; margin-top: 12px; }
.quick-tag { cursor: pointer; border-radius: 14px; justify-content: flex-start; }
.chat-msg { margin-bottom: 12px; }
.chat-msg.user { text-align: right; }
.chat-msg.user .msg-bubble {
  display: inline-block; background: #409eff; color: #fff;
  padding: 8px 14px; border-radius: 16px 4px 16px 16px;
  max-width: 85%; text-align: left; font-size: 14px;
}
.chat-msg.assistant .msg-bubble {
  display: inline-block; background: #f0f0f0; color: #333;
  padding: 8px 14px; border-radius: 4px 16px 16px 16px;
  max-width: 90%; text-align: left; font-size: 14px;
}
.product-list { margin-top: 8px; display: flex; flex-direction: column; gap: 8px; }
.product-chip {
  display: flex; gap: 10px; background: #fff; border: 1px solid #e4e7ed;
  border-radius: 8px; padding: 6px; cursor: pointer; align-items: center;
}
.product-chip:hover { border-color: #409eff; }
.product-img { width: 44px; height: 44px; border-radius: 6px; object-fit: cover; }
.product-info { line-height: 1.4; min-width: 0; }
.product-name { font-size: 13px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.product-price { font-size: 12px; color: #f56c6c; }
.chat-input { margin-top: 8px; }
.typing-dots { display: inline-flex; gap: 4px; padding: 8px 14px; }
.typing-dots span {
  width: 8px; height: 8px; border-radius: 50%;
  background: #ccc; animation: typing 1.4s infinite;
}
.typing-dots span:nth-child(2) { animation-delay: 0.2s; }
.typing-dots span:nth-child(3) { animation-delay: 0.4s; }
@keyframes typing { 0%,60%,100% { opacity: 0.3; } 30% { opacity: 1; } }

@media (max-width: 768px) {
  /* 手机上下留白收窄，尽量多给对话区高度 */
  .ai-chatbot { bottom: 16px; right: 16px; }
  .chat-window {
    width: calc(100vw - 24px);
    height: calc(100vh - 80px);
  }
  .chat-msg.user .msg-bubble,
  .chat-msg.assistant .msg-bubble { max-width: 92%; }
}
</style>
