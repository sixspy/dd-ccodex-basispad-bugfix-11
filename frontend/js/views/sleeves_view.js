window.SleevesView = {
  props: ["rows"],
  emits: ["refresh"],
  template: `
  <div class="panel">
    <h3>策略纸面簿</h3>
    <table>
      <thead><tr><th>编码</th><th>名称</th><th>负责人</th><th>权益</th><th>敞口上限</th><th>状态</th><th>费率计提</th></tr></thead>
      <tbody>
        <tr v-for="r in rows" :key="r.id">
          <td>{{ r.code }}</td><td>{{ r.title }}</td><td>{{ r.owner }}</td>
          <td>{{ r.base_equity }}</td><td>{{ r.max_gross_exposure }}</td>
          <td><span class="tag" :class="r.status==='active'?'ok':(r.status==='frozen'?'warn':'')">{{ r.status }}</span></td>
          <td>
            <!-- basispad-bugfix-11：冻结簿禁止费率计提入账，正式 ledger 零增、已实现零改 -->
            <span v-if="r.status==='frozen'" class="tag bad">禁费率计提（仅影子台账）</span>
            <span v-else class="tag ok">可正式计提</span>
          </td>
        </tr>
      </tbody>
    </table>
    <p class="meta">frozen 冻结簿的费率支付不进正式台账、不改已实现盈亏，仅在影子口径留痕；active 簿正常入账。</p>
  </div>`
};
