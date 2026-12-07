import 'package:flutter/material.dart';
import 'package:solar_icons/solar_icons.dart';

import '../../providers/auth_provider.dart';
import '../../services/api_service.dart';
import '../desktop_style.dart';
import '../widgets/desktop_motion.dart';
import '../widgets/desktop_ui.dart';
import '../widgets/ws_card.dart';

/// 桌面端「广告利润」页：含广告费（CPS + 京准通）的利润口径，对应 web `#page-adprofit`。
class DesktopAdProfitScreen extends StatefulWidget {
  const DesktopAdProfitScreen({
    super.key,
    required this.auth,
    required this.onNavigate,
  });

  final AuthProvider auth;
  final void Function(String route) onNavigate;

  @override
  State<DesktopAdProfitScreen> createState() => _DesktopAdProfitScreenState();
}

class _DesktopAdProfitScreenState extends State<DesktopAdProfitScreen> {
  String _from = wsYesterday();
  String _to = wsYesterday();
  bool _allWh = false;
  bool _loading = true;
  String? _error;
  Map<String, dynamic> _summary = const {};
  Map<String, dynamic> _skus = const {};
  final TextEditingController _kw = TextEditingController();

  @override
  void initState() {
    super.initState();
    _load();
  }

  @override
  void dispose() {
    _kw.dispose();
    super.dispose();
  }

  Future<void> _load() async {
    setState(() {
      _loading = true;
      _error = null;
    });
    try {
      final wh = _allWh ? 'all' : '';
      final res = await Future.wait([
        ApiService.adProfitSummary(dateFrom: _from, dateTo: _to, wh: wh),
        ApiService.adProfitSkus(dateFrom: _from, dateTo: _to, wh: wh),
      ]);
      if (!mounted) return;
      setState(() {
        _summary = (res[0] as Map).cast<String, dynamic>();
        _skus = (res[1] as Map).cast<String, dynamic>();
        _loading = false;
      });
    } on ApiException catch (e) {
      if (!mounted) return;
      setState(() {
        _error = e.message;
        _loading = false;
      });
    }
  }

  Future<void> _pickDate(bool isFrom) async {
    final initial = DateTime.tryParse(isFrom ? _from : _to) ?? DateTime.now();
    final picked = await showDatePicker(
      context: context,
      initialDate: initial,
      firstDate: DateTime(2020),
      lastDate: DateTime(2030),
    );
    if (picked == null) return;
    final v = '${picked.year.toString().padLeft(4, '0')}-'
        '${picked.month.toString().padLeft(2, '0')}-'
        '${picked.day.toString().padLeft(2, '0')}';
    setState(() {
      if (isFrom) {
        _from = v;
      } else {
        _to = v;
      }
    });
    await _load();
  }

  Map<String, dynamic> get _profit {
    final p = _summary['profit'];
    return p is Map ? p.cast<String, dynamic>() : const {};
  }

  Map<String, dynamic> get _erp {
    final e = _summary['erp'];
    return e is Map ? e.cast<String, dynamic>() : const {};
  }

  Map<String, dynamic> get _totals {
    final t = _skus['totals'];
    return t is Map ? t.cast<String, dynamic>() : const {};
  }

  @override
  Widget build(BuildContext context) {
    final profit = _profit;
    final erp = _erp;
    final totals = _totals;
    final warnings = (_summary['warnings'] as List?) ?? const [];
    return DesktopPage(
      title: '广告利润',
      subtitle: '含广告费（CPS + 京准通）的利润口径；广告费只在「扣广告后」扣一次，'
          '与财务报表默认区间一致（昨天）。',
      body: DesktopStateView(
        loading: _loading,
        error: _error,
        onRetry: _load,
        loadingText: '正在读取广告花费与利润…',
        child: ListView(
          padding: EdgeInsets.zero,
          children: [
            DesktopRise(
              index: 0,
              child: WsCard(
                child: Wrap(
                  spacing: 14,
                  runSpacing: 12,
                  crossAxisAlignment: WrapCrossAlignment.center,
                  children: [
                    DesktopLabeled(
                      label: '开始',
                      child: DesktopButton(
                        label: _from,
                        small: true,
                        onPressed: () => _pickDate(true),
                      ),
                    ),
                    DesktopLabeled(
                      label: '结束',
                      child: DesktopButton(
                        label: _to,
                        small: true,
                        onPressed: () => _pickDate(false),
                      ),
                    ),
                    _check('全仓合计', _allWh, (v) => setState(() => _allWh = v)),
                    DesktopButton(
                      label: '查询',
                      icon: SolarIconsOutline.refresh,
                      kind: DesktopButtonKind.primary,
                      onPressed: _load,
                    ),
                    const Text(
                      '口径：广告费 = CPS 花费 + 京准通花费；只扣一次。',
                      style: TextStyle(fontSize: 12, color: WsTokens.mutedLight),
                    ),
                  ],
                ),
              ),
            ),
            DesktopRise(
              index: 1,
              child: WsCard(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    const WsCardHead(title: '利润总览', icon: SolarIconsOutline.chartSquare),
                    Wrap(
                      spacing: 12,
                      runSpacing: 12,
                      children: [
                        _stat('ERP 收入', wsMoney(wsD(erp['revenue']))),
                        _stat('毛利（扣广告前）', wsMoney(wsD(profit['gross_before_ads']))),
                        _stat('CPS 花费', wsMoney(wsD(profit['cps_total']))),
                        _stat('京准通花费', wsMoney(wsD(profit['jzt_total']))),
                        _stat('广告费合计', wsMoney(wsD(profit['ads_total'])), color: WsTokens.amber),
                        _stat('毛利（扣广告后）', wsMoney(wsD(profit['gross_after_ads'])),
                            color: WsTokens.primary),
                        _stat('净利（扣广告前）', wsMoney(wsD(profit['net_before_ads']))),
                        _stat('净利（扣广告后）', wsMoney(wsD(profit['net_after_ads'])),
                            color: WsTokens.green),
                      ],
                    ),
                    const SizedBox(height: 10),
                    Text(
                      '广告费率 ${profit['ad_rate'] == null ? '—' : '${(wsD(profit['ad_rate']) * 100).toStringAsFixed(1)}%'}'
                      ' · 扣广告后净利率 ${profit['net_margin_after'] == null ? '—' : '${(wsD(profit['net_margin_after']) * 100).toStringAsFixed(1)}%'}'
                      ' · SKU ${wsI(totals['sku_count'])} 个',
                      style: const TextStyle(fontSize: 12, color: WsTokens.mutedLight),
                    ),
                  ],
                ),
              ),
            ),
            if (warnings.isNotEmpty)
              DesktopRise(
                index: 2,
                child: DesktopNotice(
                  warnings.map((w) => '· $w').join('\n'),
                  kind: DesktopNoticeKind.warn,
                ),
              ),
            DesktopRise(
              index: 3,
              child: WsCard(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    WsCardHead(
                      title: '按 SKU 的含广告费利润',
                      icon: SolarIconsOutline.list,
                      trailing: SizedBox(
                        width: 260,
                        child: DesktopTextField(
                          controller: _kw,
                          hintText: '搜索 SKU / 商品名（入仓品 / 未匹配ERP / 未填编码）',
                          onChanged: (_) => setState(() {}),
                        ),
                      ),
                    ),
                    DesktopGrid(
                      dense: true,
                      cols: const [
                        DesktopCol('SKU', width: 150),
                        DesktopCol('商品', width: 240),
                        DesktopCol('销量', width: 90, right: true),
                        DesktopCol('收入', width: 120, right: true),
                        DesktopCol('CPS', width: 110, right: true),
                        DesktopCol('京准通', width: 110, right: true),
                        DesktopCol('广告费', width: 120, right: true),
                        DesktopCol('毛利(扣广告后)', width: 140, right: true),
                      ],
                      emptyText: '该区间没有 SKU 数据',
                      rows: [
                        for (final r in _skuRows.take(200))
                          DesktopRow(
                            cells: [
                              wsCell(wsS(r['sku']), tip: wsS(r['sku'])),
                              wsCell(_skuName(r), tip: _skuName(r)),
                              wsCell(wsTrim(wsD(r['qty']), digits: 4)),
                              wsCell(wsMoney(wsD(r['revenue']))),
                              wsCell(wsMoney(wsD(r['cps']))),
                              wsCell(wsMoney(wsD(r['jzt']))),
                              wsCell(wsMoney(wsD(r['ads_total'])), color: WsTokens.amber),
                              wsCell(wsMoney(wsD(r['gross_after'])),
                                  color: wsD(r['gross_after']) >= 0 ? WsTokens.green : WsTokens.red,
                                  bold: true),
                            ],
                          ),
                      ],
                    ),
                    if (_skuRows.length > 200)
                      Padding(
                        padding: const EdgeInsets.only(top: 8),
                        child: Text('仅显示前 200 行（共 ${_skuRows.length} 行），可缩小日期范围',
                            style: const TextStyle(fontSize: 12, color: WsTokens.mutedLight)),
                      ),
                  ],
                ),
              ),
            ),
          ],
        ),
      ),
    );
  }

  List<Map<String, dynamic>> get _skuRows {
    var rows = [for (final r in (_skus['rows'] as List? ?? const [])) if (r is Map) r.cast<String, dynamic>()];
    final kw = _kw.text.trim().toLowerCase();
    if (kw.isNotEmpty) {
      rows = rows.where((r) {
        final tags = <String>[
          wsS(r['sku']),
          wsS(r['name']),
          if (r['is_warehouse_in'] == true) '入仓品',
          if (r['no_code'] == true) '未填编码',
          if (r['ad_only'] == true && r['unknown'] == true) '未匹配ERP',
          if (r['ad_only'] == true && r['unknown'] != true) '有资料无成交 有资料 · 无成交',
        ].join(' ').toLowerCase();
        return tags.contains(kw);
      }).toList();
    }
    return rows;
  }

  String _skuName(Map<String, dynamic> r) {
    final name = wsS(r['name'], fallback: '—');
    final tags = <String>[
      if (r['is_warehouse_in'] == true) '入仓',
      if (r['ad_only'] == true) r['unknown'] == true ? '未匹配ERP' : '有资料·无成交',
      if (r['no_code'] == true) '未填编码',
    ];
    return tags.isEmpty ? name : '$name（${tags.join(' / ')}）';
  }

  Widget _check(String label, bool value, ValueChanged<bool> onChanged) {
    return InkWell(
      onTap: () => onChanged(!value),
      child: Row(
        mainAxisSize: MainAxisSize.min,
        children: [
          Checkbox(
            value: value,
            visualDensity: VisualDensity.compact,
            materialTapTargetSize: MaterialTapTargetSize.shrinkWrap,
            onChanged: (v) => onChanged(v ?? false),
          ),
          Text(label, style: const TextStyle(fontSize: 12.5)),
        ],
      ),
    );
  }

  Widget _stat(String label, String value, {Color? color}) {
    return Container(
      width: 178,
      padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 10),
      decoration: BoxDecoration(
        color: color == null ? WsTokens.cardLight : color.withValues(alpha: 0.08),
        borderRadius: BorderRadius.circular(WsTokens.radius),
        border: Border.all(color: WsTokens.borderLight),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(label,
              style: const TextStyle(fontSize: 11.5, color: WsTokens.mutedLight)),
          const SizedBox(height: 4),
          Text(value,
              style: TextStyle(
                  fontSize: 15,
                  fontWeight: FontWeight.w700,
                  color: color ?? WsTokens.ink)),
        ],
      ),
    );
  }
}
