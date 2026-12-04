import 'package:file_picker/file_picker.dart';
import 'package:flutter/material.dart';
import 'package:intl/intl.dart';

import '../../services/api_service.dart';
import '../mobile_style.dart';
import '../widgets/mobile_page.dart';
import '../widgets/parts.dart';

/// 移动端「入仓」页：入仓记录列表 + 手动入仓 + 贴单 Excel 导入。
class WarehouseInPage extends StatefulWidget {
  const WarehouseInPage({super.key});

  @override
  State<WarehouseInPage> createState() => _WarehouseInPageState();
}

class _WarehouseInPageState extends State<WarehouseInPage> {
  final NumberFormat _money =
      NumberFormat.currency(locale: 'zh_CN', symbol: '¥', decimalDigits: 2);
  final TextEditingController _kw = TextEditingController();

  late String _from;
  late String _to;
  List<Map<String, dynamic>> _rows = [];
  Map<String, dynamic> _total = const {};
  bool _loading = true;
  String? _error;
  bool _busy = false;

  @override
  void initState() {
    super.initState();
    final now = DateTime.now();
    _to = DateFormat('yyyy-MM-dd').format(now);
    _from = DateFormat('yyyy-MM-dd').format(now.subtract(const Duration(days: 29)));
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

  String _q(num v) => v == v.roundToDouble() ? v.toStringAsFixed(0) : v.toStringAsFixed(2);

  void _toast(String msg, {bool error = false}) {
    if (!mounted) return;
    ScaffoldMessenger.of(context).showSnackBar(SnackBar(
      content: Text(msg),
      backgroundColor: error ? Colors.red.shade600 : null,
    ));
  }

  Future<void> _load() async {
    setState(() {
      _loading = true;
      _error = null;
    });
    try {
      final r = await ApiService.warehouseIns(
        dateFrom: _from,
        dateTo: _to,
        q: _kw.text.trim(),
      );
      if (!mounted) return;
      setState(() {
        _rows = [
          for (final x in (r['items'] as List? ?? const []))
            if (x is Map) x.cast<String, dynamic>(),
        ];
        _total = (r['total'] is Map) ? (r['total'] as Map).cast<String, dynamic>() : const {};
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
    return MobilePage(
      title: '入仓',
      back: true,
      onRefresh: _load,
      actions: [
        IconButton(
          onPressed: _busy ? null : _importSticker,
          icon: const Icon(Icons.upload_file_outlined),
          tooltip: '贴单 Excel 导入',
        ),
        IconButton(
          onPressed: _busy ? null : _manualInbound,
          icon: const Icon(Icons.add),
          tooltip: '手动入仓',
        ),
      ],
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
                    hint: '筛选采购单号 / 入仓品 / 备注',
                    onChanged: (_) {},
                  ),
                  const SizedBox(height: 8),
                  Row(
                    children: [
                      OutlinedButton(onPressed: _load, child: const Text('查询')),
                      const SizedBox(width: 10),
                      Expanded(
                        child: Text(
                          '共 ${_rows.length} 条 · 收入 ${_money.format(_d(_total['amount']))}'
                          ' · 毛利 ${_money.format(_d(_total['profit']))}',
                          style: const TextStyle(fontSize: 12, color: Mc.inkThird),
                          overflow: TextOverflow.ellipsis,
                        ),
                      ),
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
            if (!_loading && _error == null && _rows.isEmpty)
              const Padding(
                padding: EdgeInsets.symmetric(vertical: 24),
                child: Center(
                    child: Text('该区间没有入仓记录', style: TextStyle(fontSize: 13, color: Mc.inkThird))),
              ),
            for (final r in _rows) _rowCard(r),
          ],
        ),
      ),
    );
  }

  Widget _rowCard(Map<String, dynamic> r) {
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
                  child: Text(
                    _s(r['product_name']).isEmpty ? _s(r['name']) : _s(r['product_name']),
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: const TextStyle(
                        fontSize: 14, fontWeight: FontWeight.w600, color: Mc.ink),
                  ),
                ),
                Text(_money.format(_d(r['amount'])),
                    style: const TextStyle(
                        fontSize: 14, fontWeight: FontWeight.w700, color: Mc.ink)),
              ],
            ),
            const SizedBox(height: 4),
            Text(
              '${_q(_d(r['quantity']))}${_s(r['unit'])} × ${_money.format(_d(r['unit_price']))}'
              ' · ${_s(r['date'])}',
              style: const TextStyle(fontSize: 12, color: Mc.inkThird),
            ),
            Text(
              '成本 ${_money.format(_d(r['cogs']))} · 运费 ${_money.format(_d(r['freight_total']))}'
              ' · 毛利 ${_money.format(_d(r['profit']))}',
              style: const TextStyle(fontSize: 12, color: Mc.inkThird),
            ),
            if (_s(r['purchase_no']).isNotEmpty || _s(r['remark']).isNotEmpty)
              Text(
                '${_s(r['purchase_no']).isEmpty ? '' : '采购单 ${_s(r['purchase_no'])}'}${_s(r['remark']).isEmpty ? '' : ' · ${_s(r['remark'])}'}',
                style: const TextStyle(fontSize: 12, color: Mc.inkThird),
              ),
          ],
        ),
      ),
    );
  }

  /// 手动入仓：选入仓品 + 数量 / 单价 / 运费 / 采购单号 / 日期 / 付款状态
  Future<void> _manualInbound() async {
    List<Map<String, dynamic>> products = [];
    try {
      products = [
        for (final p in await ApiService.warehouseProducts())
          if (p is Map) p.cast<String, dynamic>(),
      ];
    } on ApiException catch (e) {
      _toast('读取入仓品失败：${e.message}', error: true);
      return;
    }
    if (products.isEmpty) {
      _toast('还没有入仓品资料，请先在电脑端新增入仓品', error: true);
      return;
    }
    Map<String, dynamic> cur = products.first;
    final qtyCtl = TextEditingController(text: '1');
    final priceCtl = TextEditingController(
        text: _q(_d(cur['purchase_price'])));
    final freightCtl = TextEditingController(text: _q(_d(cur['freight'])));
    final poCtl = TextEditingController();
    final remarkCtl = TextEditingController();
    final dateCtl = TextEditingController(text: _to);
    String payStatus = 'paid';

    final ok = await showDialog<bool>(
      context: context,
      builder: (c) => StatefulBuilder(
        builder: (c, sd) => AlertDialog(
          title: const Text('手动入仓'),
          content: SizedBox(
            width: 440,
            child: SingleChildScrollView(
              child: Column(
                mainAxisSize: MainAxisSize.min,
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  DropdownButtonFormField<int>(
                    initialValue: _i(cur['id']),
                    isExpanded: true,
                    decoration: const InputDecoration(labelText: '入仓品', isDense: true),
                    items: [
                      for (final p in products)
                        DropdownMenuItem<int>(
                          value: _i(p['id']),
                          child: Text('${p['name'] ?? ''}（${p['category'] ?? '—'}）',
                              overflow: TextOverflow.ellipsis),
                        ),
                    ],
                    onChanged: (v) => sd(() {
                      cur = products.firstWhere((p) => _i(p['id']) == v,
                          orElse: () => products.first);
                      priceCtl.text = _q(_d(cur['purchase_price']));
                      freightCtl.text = _q(_d(cur['freight']));
                    }),
                  ),
                  const SizedBox(height: 8),
                  Row(
                    children: [
                      Expanded(
                        child: TextField(
                          controller: qtyCtl,
                          keyboardType: const TextInputType.numberWithOptions(decimal: true),
                          decoration: const InputDecoration(
                              labelText: '数量（袋）', isDense: true),
                        ),
                      ),
                      const SizedBox(width: 8),
                      Expanded(
                        child: TextField(
                          controller: priceCtl,
                          keyboardType: const TextInputType.numberWithOptions(decimal: true),
                          decoration: const InputDecoration(
                              labelText: '采购价（元/袋）', isDense: true),
                        ),
                      ),
                    ],
                  ),
                  const SizedBox(height: 8),
                  Row(
                    children: [
                      Expanded(
                        child: TextField(
                          controller: freightCtl,
                          keyboardType: const TextInputType.numberWithOptions(decimal: true),
                          decoration: const InputDecoration(
                              labelText: '运费（元/袋）', isDense: true),
                        ),
                      ),
                      const SizedBox(width: 8),
                      Expanded(
                        child: TextField(
                          controller: poCtl,
                          decoration: const InputDecoration(
                              labelText: '采购单号', isDense: true),
                        ),
                      ),
                    ],
                  ),
                  const SizedBox(height: 8),
                  Row(
                    children: [
                      Expanded(
                        child: TextField(
                          controller: dateCtl,
                          decoration: const InputDecoration(
                              labelText: '日期（YYYY-MM-DD）', isDense: true),
                        ),
                      ),
                      const SizedBox(width: 8),
                      DropdownButton<String>(
                        value: payStatus,
                        items: const [
                          DropdownMenuItem(value: 'paid', child: Text('已付款')),
                          DropdownMenuItem(value: 'unpaid', child: Text('待付款')),
                        ],
                        onChanged: (v) => sd(() => payStatus = v ?? 'paid'),
                      ),
                    ],
                  ),
                  const SizedBox(height: 8),
                  TextField(
                    controller: remarkCtl,
                    decoration: const InputDecoration(labelText: '备注', isDense: true),
                  ),
                ],
              ),
            ),
          ),
          actions: [
            TextButton(onPressed: () => Navigator.pop(c, false), child: const Text('取消')),
            TextButton(onPressed: () => Navigator.pop(c, true), child: const Text('确认入仓')),
          ],
        ),
      ),
    );
    final body = <String, dynamic>{
      'product_id': _i(cur['id']),
      'product_name': _s(cur['name']),
      'category': _s(cur['category']),
      'unit': _s(cur['unit']).isEmpty ? '袋' : _s(cur['unit']),
      'purchase_no': poCtl.text.trim(),
      'quantity': _d(double.tryParse(qtyCtl.text.trim())),
      'unit_price': _d(double.tryParse(priceCtl.text.trim())),
      'freight': _d(double.tryParse(freightCtl.text.trim())),
      'date': dateCtl.text.trim().isEmpty ? _to : dateCtl.text.trim(),
      'remark': remarkCtl.text.trim(),
      'pay_status': payStatus,
    };
    qtyCtl.dispose();
    priceCtl.dispose();
    freightCtl.dispose();
    poCtl.dispose();
    remarkCtl.dispose();
    dateCtl.dispose();
    if (ok != true) return;
    if (!(body['quantity'] > 0)) {
      _toast('数量要大于 0', error: true);
      return;
    }
    setState(() => _busy = true);
    try {
      await ApiService.createWarehouseIn(body);
      _toast('入仓成功');
      await _load();
    } on ApiException catch (e) {
      _toast('入仓失败：${e.message}', error: true);
    }
    if (mounted) setState(() => _busy = false);
  }

  /// 贴单 Excel 导入：先预览再确认（确认才落库）
  Future<void> _importSticker() async {
    final picked = await FilePicker.platform.pickFiles(
      type: FileType.custom,
      allowedExtensions: ['xlsx', 'xls'],
    );
    final path = picked?.files.single.path;
    if (path == null) return;
    setState(() => _busy = true);
    Map<String, dynamic> preview;
    try {
      preview = await ApiService.warehouseImportPreview(path, date: _to);
    } on ApiException catch (e) {
      if (mounted) setState(() => _busy = false);
      _toast('解析失败：${e.message}', error: true);
      return;
    }
    if (mounted) setState(() => _busy = false);
    final items = [
      for (final x in ((preview['rows'] ?? preview['items']) as List? ?? const []))
        if (x is Map) x.cast<String, dynamic>(),
    ];
    if (items.isEmpty) {
      _toast('没有解析出可入仓的行', error: true);
      return;
    }
    if (!mounted) return;
    final ok = await showDialog<bool>(
      context: context,
      builder: (c) => AlertDialog(
        title: const Text('确认贴单导入'),
        content: SizedBox(
          width: 440,
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text('解析出 ${items.length} 行（日期 ${_to}），确认后才会入仓。',
                  style: const TextStyle(fontSize: 12.5, color: Mc.inkThird)),
              const SizedBox(height: 8),
              ConstrainedBox(
                constraints: const BoxConstraints(maxHeight: 260),
                child: SingleChildScrollView(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      for (final it in items.take(60))
                        Padding(
                          padding: const EdgeInsets.symmetric(vertical: 3),
                          child: Text(
                            '${_s(it['product_name']).isEmpty ? _s(it['name']) : _s(it['product_name'])}'
                            ' · ${_q(_d(it['quantity']))}${_s(it['unit'])}'
                            ' · ${_money.format(_d(it['unit_price']))}',
                            style: const TextStyle(fontSize: 12),
                          ),
                        ),
                    ],
                  ),
                ),
              ),
            ],
          ),
        ),
        actions: [
          TextButton(onPressed: () => Navigator.pop(c, false), child: const Text('取消')),
          TextButton(onPressed: () => Navigator.pop(c, true), child: const Text('确认导入')),
        ],
      ),
    );
    if (ok != true) return;
    setState(() => _busy = true);
    try {
      final r = await ApiService.warehouseImportConfirm(items, date: _to);
      _toast('导入完成：入仓 ${r['created'] ?? items.length} 条'
          '${r['failed_count'] != null && r['failed_count'] != 0 ? '，失败 ${r['failed_count']} 条' : ''}');
      await _load();
    } on ApiException catch (e) {
      _toast('导入失败：${e.message}', error: true);
    }
    if (mounted) setState(() => _busy = false);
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
