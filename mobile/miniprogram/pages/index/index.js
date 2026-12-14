const api = require('../../utils/api');
const app = getApp();

Page({
  data: {
    mode: 'admin', token: '', subject: '', logged: false, role: '',
    loading: false, overview: null,
    stats: { users: 0, devices: 0, templates: 0, requests: 0, today: 0 }
  },

  onLoad() {
    if (app.globalData.token || app.globalData.subject) {
      this.setData({ logged: true, role: app.globalData.role });
      this.loadOverview();
    }
  },

  switchMode(e) {
    this.setData({ mode: e.currentTarget.dataset.mode });
  },

  onInput(e) {
    this.setData({ [e.currentTarget.dataset.field]: e.detail.value });
  },

  async login() {
    const secret = this.data.token.trim();
    if (!secret) return wx.showToast({ title: '请输入管理员密码或 Token', icon: 'none' });
    this.setData({ loading: true });
    try {
      const out = await api.request('/api/mobile/login', {
        method: 'POST', data: { token: secret, password: secret }
      });
      app.globalData.token = out.token || secret;
      app.globalData.subject = 'admin';
      app.globalData.role = out.role;
      wx.setStorageSync('caos-session', { token: app.globalData.token, subject: 'admin', role: out.role });
      this.setData({ logged: true, role: out.role });
      this.loadOverview();
    } catch (e) {
      wx.showToast({ title: e.message, icon: 'none' });
    } finally {
      this.setData({ loading: false });
    }
  },

  async loadOverview() {
    try {
      const d = await api.request('/api/mobile/overview');
      this.setData({
        overview: d,
        stats: {
          users: (d.stats && d.stats.user && d.stats.user.total) || 0,
          devices: (d.devices || []).length,
          templates: (d.biometrics && d.biometrics.total) || 0,
          requests: d.requests || 0,
          today: d.today_attendance || 0
        }
      });
    } catch (e) {
      wx.showToast({ title: e.message, icon: 'none' });
    }
  },

  goRecords() { wx.navigateTo({ url: '/pages/records/records' }); },
  goEnroll() { wx.navigateTo({ url: '/pages/enroll/enroll' }); },
  goProfile() { wx.navigateTo({ url: '/pages/profile/profile' }); },

  logout() {
    app.globalData.token = '';
    app.globalData.subject = '';
    app.globalData.role = '';
    wx.removeStorageSync('caos-session');
    this.setData({ logged: false, overview: null });
  }
});
