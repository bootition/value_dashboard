import { createApp } from 'vue'
import { createRouter, createWebHistory } from 'vue-router'
import App from './App.vue'
import { installWriteTokenInterceptor } from './http'
import './style.css'

// 路由定义 - 4个页面 (PRD §5)
const router = createRouter({
  history: createWebHistory(),
  routes: [
    {
      path: '/',
      redirect: '/screening',
    },
    {
      path: '/screening',
      name: 'screening',
      component: () => import('./views/ScreeningPage.vue'),
      meta: { title: '筛选' },
    },
    {
      path: '/watchlist',
      name: 'watchlist',
      component: () => import('./views/WatchlistPage.vue'),
      meta: { title: '自选列表' },
    },
    {
      path: '/stock',
      name: 'stock-search',
      component: () => import('./views/StockSearchPage.vue'),
      meta: { title: '个股详情' },
    },
    {
      path: '/stock/:code',
      name: 'stock-detail',
      component: () => import('./views/StockDetailPage.vue'),
      meta: { title: '个股详情' },
    },
    {
      path: '/index',
      name: 'index-dashboard',
      component: () => import('./views/IndexPage.vue'),
      meta: { title: '指数' },
    },
    {
      path: '/index/:code',
      name: 'index-detail',
      component: () => import('./views/IndexDetailPage.vue'),
      meta: { title: '指数详情' },
    },
    {
      path: '/blacklist',
      name: 'blacklist',
      component: () => import('./views/BlacklistPage.vue'),
      meta: { title: '黑名单' },
    },
    {
      path: '/data-status',
      name: 'data-status',
      component: () => import('./views/DataStatusPage.vue'),
      meta: { title: '数据状态' },
    },
    {
      path: '/industry-research',
      name: 'industry-research',
      component: () => import('./views/IndustryResearchPage.vue'),
      meta: { title: '行业研究' },
    },
    {
      path: '/:pathMatch(.*)*',
      name: 'not-found',
      component: () => import('./views/NotFoundPage.vue'),
      meta: { title: '页面不存在' },
    },
  ],
})

// 路由导航后更新页面标题
router.afterEach((to) => {
  const title = to.meta.title as string
  document.title = title ? `${title} - Value Dashboard` : 'Value Dashboard'
})

const app = createApp(App)
installWriteTokenInterceptor()
app.use(router)
app.mount('#app')
