// 点示例只预填，用户编辑后自行发送。
Component({
  properties: {
    kicker: { type: String, value: '行迹 · 你的旅行搭子' },
    title: { type: String, value: '想去哪儿？' },
    sub: { type: String, value: '说说去哪、玩几天，我来排每天的路线' },
    prompts: { type: Array, value: ['北京 3 天，带爸妈不赶路', '周末杭州 citywalk', '成都 4 天，喜欢人文和本地菜'] }
  },
  methods: { onPrompt(e) { this.triggerEvent('prompt', { text: e.currentTarget.dataset.text }); } }
});
