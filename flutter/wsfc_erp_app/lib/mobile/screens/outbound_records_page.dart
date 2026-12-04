import 'package:flutter/material.dart';
import 'package:intl/intl.dart';

import '../../services/api_service.dart';
import '../mobile_style.dart';
import '../widgets/mobile_page.dart';
import '../widgets/parts.dart';

/// 出库记录（移动端）：查历史出库单、看明细、做销售退货（红冲）。
class OutboundRecordsPage extends StatefulWidget {
  const OutboundRecordsPage({super.key});

  @override
  State<OutboundRecordsPage> createState() => _OutboundRecordsPageState();
}

class _OutboundRecordsPageState extends State<OutboundRecordsPage> {
  final TextEditingController _kw = TextEditingController();
  final NumberFormat _money =
      NumberFormat.currency(locale: 'zh_CN', symbol: '¥', decimalDigits: 2);

  late String _from;
  late String _to;
  List<Map<String, dynamic>> _rows = [];
  bool _loading = true;
  String? _error;
  int? _openId;

  @override
  void initState() {
    super.initState();
    final now = DateTime.now();
    _to = DateFormat('yyyy-MM-dd').format(now);
    _from = DateFormat('yyyy-MM-dd').format(now.subtract(const Duration(days: 6)));
    _load();
  }

  @override
  void dispose() {
    _kw.dispose();
    super.dispose();
  }

  static String _s(dynamic v) => v?.toString() ?? '';
  static double _d(dynamic v) =>
      v is num ? v.toDouble() : (double.tryParse(v?.toString() ?? '') ?? 0);
  static int _i(dynamic v) =>
      v is num ? v.toInt() : (int.tryParse(v?.toString() ?? '') ?? 0);

  String _trim(num v, {int digits = 4}) {
    final s = v
        .toDouble()
        .toStringAsFixed(digits)
        .replaceAll(RegExp(r'0+$'), '')
        .replaceAll(RegExp(r'\.$'), '');
    return s.isEmpty ? '0' : s;
  }

  String _moneyText(dynamic v) => _money.format(_d(v));

  void _toast(String msg) {
    if (!mounted) return;
    ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text(msg)));
  }

  Future<void> _load() async {
    setState(() {
      _loading = true;
      _error = null;
    });
    try {
      final list = await ApiService.outbounds(dateFrom: _from, dateTo: _to);
      if (!mounted) return;
      setState(() {
        _rows = [
          for (final r in list)
            if (r is Map) Map<String, dynamic>.from(r),
        ];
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
    final v = DateFormat('yyyy-MM-dd').format(picked);
    setState(() {
      if (isFrom) {
        _from = v;
      } else {
        _to = v;
      }
    });
    await _load();
  }

  @override
  Widget build(BuildContext context) {
    final kw = _kw.text.trim().toLowerCase();
    final rows = kw.isEmpty
        ? _rows
        : _rows
            .where((r) => '${_s(r['code'])} ${_s(r['customer'])}'.toLowerCase().contains(kw))
            .toList();
    return MobilePage(
      title: '出库记录',
      tabIndex: 1,
      back: true,
      onRefresh: _load,
      body: SingleChildScrollView(
        physics: const AlwaysScrollableScrollPhysics(),
        padding: const EdgeInsets.fromLTRB(14, 10, 14, 28),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            GlassPanel(
              padding: const EdgeInsets.fromLTRB(14, 12, 14, 12),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Row(
                    children: [
                      Expanded(
                        child: _DateChip(label: '起', value: _from, onTap: () => _pickDate(true)),
                      ),
                      const SizedBox(width: 8),
                      Expanded(
                        child: _DateChip(label: '止', value: _to, onTap: () => _pickDate(false)),
                      ),
                    ],
                  ),
                  const SizedBox(height: 8),
                  CellInput(
                    controller: _kw,
                    hint: '筛选单号 / 客户',
                    onChanged: (_) => setState(() {}),
                  ),
                  const SizedBox(height: 8),
                  Row(
                    children: [
                      OutlinedButton(onPressed: _load, child: const Text('查询')),
                      const SizedBox(width: 10),
                      Text('共 ${rows.length} 单',
                          style: const TextStyle(fontSize: 12, color: Mc.inkThird)),
                    ],
                  ),
                ],
              ),
            ),
            const SizedBox(height: 12),
            if (_loading)
              const Center(
                  child: Padding(padding: EdgeInsets.all(24), child: CircularProgressIndicator())),
            if (_error != null)
              Padding(
                padding: const EdgeInsets.symmetric(vertical: 8),
                child: Text('加载失败：$_error',
                    style: const TextStyle(fontSize: 12.5, color: Mc.warn)),
              ),
            if (!_loading && _error == null && rows.isEmpty)
              const Padding(
                padding: EdgeInsets.symmetric(vertical: 24),
                child: Center(
                    child: Text('暂无出库记录', style: TextStyle(fontSize: 13, color: Mc.inkThird))),
              ),
            for (final r in rows) _recordCard(r),
          ],
        ),
      ),
    );
  }

  Widget _recordCard(Map<String, dynamic> r) {
    final id = _i(r['id']);
    final isReturn = r['is_return'] == true;
    final adjust = _d(r['adjust_amount']);
    final finalAmount =
        r['final_amount'] != null ? _d(r['final_amount']) : _d(r['total_amount']) + adjust;
    final open = _openId == id;
    final lines = [for (final l in (r['lines'] as List? ?? const [])) if (l is Map) l];
    return Padding(
      padding: const EdgeInsets.only(bottom: 10),
      child: GlassPanel(
        padding: const EdgeInsets.fromLTRB(14, 12, 14, 12),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                Expanded(
                  child: Text(_s(r['code']),
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: const TextStyle(
                          fontSize: 14, fontWeight: FontWeight.w600, color: Mc.ink)),
                ),
                if (isReturn)
                  const Padding(
                    padding: EdgeInsets.only(right: 6),
                    child: Text('退货', style: TextStyle(fontSize: 11, color: Mc.warn)),
                  ),
                Text(_moneyText(finalAmount),
                    style: const TextStyle(
                        fontSize: 14, fontWeight: FontWeight.w700, color: Mc.ink)),
              ],
            ),
            const SizedBox(height: 4),
            Text('${_s(r['customer']).isEmpty ? '—' : _s(r['customer'])} · ${_s(r['date'])}',
                style: const TextStyle(fontSize: 12, color: Mc.inkThird)),
            Text(
              '成本 ${_moneyText(r['total_cogs'])} · 费用 ${_moneyText(r['total_fee'])} · '
              '净利 ${_moneyText(r['net_profit'])}',
              style: const TextStyle(fontSize: 12, color: Mc.inkThird),
            ),
            if (adjust != 0)
              Text(
                '调整 ${adjust > 0 ? '+' : '-'}${_moneyText(adjust.abs())} · '
                '销售收入 ${_moneyText(r['total_amount'])}',
                style: const TextStyle(fontSize: 12, color: Mc.warn),
              ),
            const SizedBox(height: 4),
            Row(
              children: [
                TextButton(
                  onPressed: () => setState(() => _openId = open ? null : id),
                  child: Text(open ? '收起明细' : '查看明细'),
                ),
                if (!isReturn)
                  TextButton(
                    onPressed: () => _returnOutbound(id),
                    child: const Text('退货', style: TextStyle(color: Mc.warn)),
                  ),
                const Spacer(),
              ],
            ),
            if (open) ...[
              const Divider(height: 12),
              for (final l in lines)
                Padding(
                  padding: const EdgeInsets.only(bottom: 4),
                  child: Row(
                    children: [
                      Expanded(
                        child: Text(
                          '${_s(l['product_name'])}'
                          '${_s(l['spec']).isEmpty ? '' : ' · ${_s(l['spec'])}'}',
                          maxLines: 1,
                          overflow: TextOverflow.ellipsis,
                          style: const TextStyle(fontSize: 12, color: Mc.ink),
                        ),
                      ),
                      Text(
                        '${_trim(_d(l['quantity']))}${_s(l['unit'])} · ${_moneyText(l['amount'])}',
                        style: const TextStyle(fontSize: 12, color: Mc.inkThird),
                      ),
                    ],
                  ),
                ),
            ],
          ],
        ),
      ),
    );
  }

  /// 销售退货（红冲）：退回的货按原单结转成本回补库存，收入/成本反向冲减
  Future<void> _returnOutbound(int id) async {
    Map<String, dynamic> info;
    try {
      info = await ApiService.outboundReturnable(id);
    } on ApiException catch (e) {
      _toast('读取可退信息失败：${e.message}');
      return;
    }
    final lines = [
      for (final l in (info['lines'] as List? ?? const []))
        if (l is Map) Map<String, dynamic>.from(l),
    ];
    if (lines.isEmpty) {
      _toast('这张单没有可退货的销售行');
      return;
    }
    final ctls = <int, TextEditingController>{
      for (final l in lines) _i(l['line_id']): TextEditingController(),
    };
    final dateCtl = TextEditingController(text: DateFormat('yyyy-MM-dd').format(DateTime.now()));
    final remarkCtl = TextEditingController();

    final ok = await showDialog<bool>(
      context: context,
      builder: (c) => StatefulBuilder(
        builder: (c, sd) {
          var amount = 0.0;
          var cogs = 0.0;
          for (final l in lines) {
            final q = _d(double.tryParse((ctls[_i(l['line_id'])]?.text ?? '').trim()));
            final totalQty = _d(l['quantity']);
            final ratio = totalQty > 0 ? q / totalQty : 0.0;
            amount += _d(l['amount']) * ratio;
            cogs += _d(l['cogs']) * ratio;
          }
          return AlertDialog(
            title: const Text('销售退货 · 红冲'),
            content: SizedBox(
              width: 420,
              child: SingleChildScrollView(
                child: Column(
                  mainAxisSize: MainAxisSize.min,
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text('原单 ${_s(info['code'])} · 客户 ${_s(info['customer'])}',
                        style: const TextStyle(fontSize: 12, color: Mc.inkThird)),
                    const SizedBox(height: 8),
                    for (final l in lines) ...[
                      Text(
                        '${_s(l['product_name'])}'
                        '${_s(l['spec']).isEmpty ? '' : ' · ${_s(l['spec'])}'}'
                        '（原 ${_trim(_d(l['quantity']))}${_s(l['unit'])}，'
                        '还能退 ${_trim(_d(l['remaining']))}）',
                        style: const TextStyle(fontSize: 12, color: Mc.ink),
                      ),
                      TextField(
                        controller: ctls[_i(l['line_id'])],
                        keyboardType: const TextInputType.numberWithOptions(decimal: true),
                        decoration: const InputDecoration(
                            isDense: true, hintText: '本次退货数量', hintStyle: TextStyle(fontSize: 12)),
                        onChanged: (_) => sd(() {}),
                      ),
                      const SizedBox(height: 8),
                    ],
                    TextField(
                      controller: dateCtl,
                      decoration: const InputDecoration(
                          isDense: true, labelText: '退货日期', labelStyle: TextStyle(fontSize: 12)),
                      onChanged: (_) => sd(() {}),
                    ),
                    const SizedBox(height: 6),
                    TextField(
                      controller: remarkCtl,
                      decoration: const InputDecoration(
                          isDense: true,
                          hintText: '备注 / 原因（如：客户用剩退回）',
                          hintStyle: TextStyle(fontSize: 12)),
                    ),
                    const SizedBox(height: 10),
                    Text(
                      '合计：退货金额 ${_moneyText(amount)}，冲减成本 ${_moneyText(cogs)}'
                      '（按原单结转成本），毛利反向 ${_moneyText(amount - cogs)}',
                      style: const TextStyle(fontSize: 12, color: Mc.inkThird, height: 1.5),
                    ),
                  ],
                ),
              ),
            ),
            actions: [
              TextButton(onPressed: () => Navigator.pop(c, false), child: const Text('取消')),
              TextButton(onPressed: () => Navigator.pop(c, true), child: const Text('确认退货')),
            ],
          );
        },
      ),
    );

    final items = <Map<String, dynamic>>[];
    for (final l in lines) {
      final q = _d(double.tryParse((ctls[_i(l['line_id'])]?.text ?? '').trim()));
      if (q > 0) items.add({'line_id': _i(l['line_id']), 'quantity': q});
    }
    final date = dateCtl.text.trim();
    final remark = remarkCtl.text.trim();
    for (final ctl in ctls.values) {
      ctl.dispose();
    }
    dateCtl.dispose();
    remarkCtl.dispose();
    if (ok != true) return;
    if (items.isEmpty) {
      _toast('请填写要退货的数量');
      return;
    }
    try {
      final res = await ApiService.returnOutbound(id, {
        'items': items,
        'date': date.isEmpty ? DateFormat('yyyy-MM-dd').format(DateTime.now()) : date,
        'remark': remark,
      });
      _toast('已退货，生成红冲单 ${_s(res['code'])}（库存已按原成本回补）');
      await _load();
    } on ApiException catch (e) {
      _toast('退货失败：${e.message}');
    }
  }
}

class _DateChip extends StatelessWidget {
  const _DateChip({required this.label, required this.value, required this.onTap});

  final String label;
  final String value;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    return InkWell(
      onTap: onTap,
      borderRadius: BorderRadius.circular(8),
      child: Container(
        padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 9),
        decoration: BoxDecoration(
          color: const Color(0xFFF0F4FA),
          borderRadius: BorderRadius.circular(8),
        ),
        child: Row(
          children: [
            Text('$label ', style: const TextStyle(fontSize: 11, color: Mc.inkThird)),
            Expanded(
              child: Text(value,
                  style: const TextStyle(fontSize: 13, color: Mc.ink),
                  overflow: TextOverflow.ellipsis),
            ),
          ],
        ),
      ),
    );
  }
}
