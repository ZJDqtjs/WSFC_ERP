<template>
  <div class="sub-page">
    <van-nav-bar title="其他收支（只读归档）" left-arrow fixed placeholder @click-left="goBack">
      <template #right>
        <van-button size="mini" type="primary" plain @click="$router.push('/ledger?tab=ai')">去记账</van-button>
      </template>
    </van-nav-bar>
    <div style="padding:12px;">
      <LedgerOtherExpTab @goto-entries="$router.push('/ledger?tab=entries')" />
    </div>
  </div>
</template>

<script setup>
import { useRouter } from 'vue-router'
import LedgerOtherExpTab from '../components/ledger/LedgerOtherExpTab.vue'

const router = useRouter()
function goBack() {
  if (window.history.length > 1) router.back()
  else router.replace('/mine')
}
</script>
