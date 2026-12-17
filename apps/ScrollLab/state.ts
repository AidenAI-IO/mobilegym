import { create } from 'zustand';
import { registerAppStore } from '@/os/appStoreRegistry';
import { SCROLL_LAB_DEFAULTS } from './data';

interface ScrollLabState {
  selectedItemId: string | null;
  scrollTop: number;
  firstVisibleOrdinal: number;
  maxFirstVisibleOrdinal: number;
}

interface ScrollLabActions {
  selectItem: (itemId: string) => void;
  recordScroll: (scrollTop: number, firstVisibleOrdinal: number) => void;
}

// Scroll positions and judge evidence belong to this page only. Recording a
// frame must not enqueue device writes during a fling.
export const useScrollLabStore = create<ScrollLabState & ScrollLabActions>((set) => ({
  selectedItemId: SCROLL_LAB_DEFAULTS.selectedItemId,
  scrollTop: 0,
  firstVisibleOrdinal: 1,
  maxFirstVisibleOrdinal: 1,
  selectItem: (itemId) => set({ selectedItemId: itemId }),
  recordScroll: (scrollTop, firstVisibleOrdinal) => set((previous) => ({
    scrollTop,
    firstVisibleOrdinal,
    maxFirstVisibleOrdinal: Math.max(previous.maxFirstVisibleOrdinal, firstVisibleOrdinal),
  })),
}));

registerAppStore('scroll_lab', useScrollLabStore, () => {
  useScrollLabStore.setState(useScrollLabStore.getInitialState(), true);
});
