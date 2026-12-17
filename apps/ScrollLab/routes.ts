import { defineRoutes } from '@/os/navigation/routes';

export const routes = defineRoutes({
  list: { path: '/', description: '固定长列表' },
  item: { path: '/item/:itemId', description: '列表项详情' },
});
