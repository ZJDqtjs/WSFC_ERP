import 'package:file_picker/file_picker.dart';
import 'package:flutter/material.dart';

import '../services/api_service.dart';
import '../mobile/widgets/mobile_page.dart';
import '../mobile/widgets/parts.dart';

class FreshScreen extends StatefulWidget {
  const FreshScreen({super.key});

  @override
  State<FreshScreen> createState() => _FreshScreenState();
}

class _FreshScreenState extends State<FreshScreen> {
  List<dynamic> _items = [];
  bool _loading = false;
  bool _planBusy = false;


  @override
  void initState() {
    super.initState();
    _loadFresh();
  }

  Future<void> _loadFresh() async {
    setState(() => _loading = true);
    try {
      final data = await ApiService.get('/api/fresh');
      setState(() => _items = (data['items'] ?? []) as List<dynamic>);
    } catch (_) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          const SnackBar(content: Text('加载鲜货现采失败')),
        );
      }
    } finally {
      if (mounted) setState(() => _loading = false);
    }
  }

  Future<void> _saveOrder() async {
    final ids = _items.map((item) => item['id'] as int).toList();
    try {
      await ApiService.post('/api/fresh/config', data: {'ids': ids});
    } catch (_) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          const SnackBar(content: Text('保存顺序失败')),
        );
      }
    }
  }

  Future<void> _importPlan() async {
    final picked = await FilePicker.platform.pickFiles(
      type: FileType.custom,
      allowedExtensions: ['xlsx', 'xls'],
    );
    final path = picked?.files.single.path;
    if (path == null) return;
    setState(() => _planBusy = true);
    try {
      final r = await ApiService.freshPlan(path);
      final items = [
        for (final x in (r['items'] as List? ?? const []))
          if (x is Map) Map<String, dynamic>.from(x),
      ];
      final skip = r['skip'];
      final skipN = skip is Map
          ? skip.values.fold<num>(0, (a, b) => a + (b is num ? b : 0))
          : (skip is num ? skip : 0);
      final failed = r['failed_count'] ?? 0;
      final unmapped = (r['unmapped'] as List? ?? const []);
      if (!mounted) return;
      await showDialog<void>(
        context: context,
        builder: (c) => AlertDialog(
          title: const Text('今日订单需求预演算'),
          content: SizedBox(
            width: 420,
            child: Column(
              mainAxisSize: MainAxisSize.min,
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(
                  '解析订单 ${r['order_count'] ?? 0} 单 · 跳过 $skipN 单'
                  '${failed != 0 ? ' · 失败 $failed 条' : ''}',
                  style: const TextStyle(fontSize: 12, color: Colors.grey),
                ),
                if (unmapped.isNotEmpty)
                  Padding(
                    padding: const EdgeInsets.only(top: 4),
                    child: Text(
                      '未关联编码：${unmapped.take(8).map((e) => e.toString()).join('、')}'
                      '${unmapped.length > 8 ? ' 等' : ''}',
                      style: const TextStyle(fontSize: 12, color: Color(0xFFE6A23C)),
                    ),
                  ),
                const SizedBox(height: 8),
                if (items.isEmpty)
                  const Text('没有需要采购的鲜货', style: TextStyle(fontSize: 12.5))
                else
                  ConstrainedBox(
                    constraints: const BoxConstraints(maxHeight: 320),
                    child: SingleChildScrollView(
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          for (final p in items)
                            Padding(
                              padding: const EdgeInsets.symmetric(vertical: 3),
                              child: Row(
                                children: [
                                  Expanded(
                                    child: Text('${p['name'] ?? ''}',
                                        style: const TextStyle(fontSize: 12.5)),
                                  ),
                                  Text(
                                    (p['suggest'] ?? 0) > 0
                                        ? '建议采购 ${_fmtNum(p['suggest'])} ${p['unit'] ?? ''}'
                                        : '库存充足',
                                    style: TextStyle(
                                      fontSize: 12,
                                      color: (p['suggest'] ?? 0) > 0
                                          ? const Color(0xFFE6A23C)
                                          : const Color(0xFF07C160),
                                    ),
                                  ),
                                ],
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
            TextButton(onPressed: () => Navigator.pop(c), child: const Text('知道了')),
          ],
        ),
      );
    } on ApiException catch (e) {
      if (mounted) {
        ScaffoldMessenger.of(context)
            .showSnackBar(SnackBar(content: Text('预演算失败：${e.message}')));
      }
    } finally {
      if (mounted) setState(() => _planBusy = false);
    }
  }

  String _fmtNum(dynamic value) {
    final n = (value ?? 0).toDouble();
    if (n % 1 == 0) return n.toStringAsFixed(0);
    return n.toStringAsFixed(2);
  }

  @override
  Widget build(BuildContext context) {
    return MobilePage(
      title: '鲜货现采',
      back: true,
      onRefresh: _loadFresh,
      actions: [
        IconButton(
          onPressed: _planBusy ? null : _importPlan,
          icon: _planBusy
              ? const SizedBox(
                  width: 18, height: 18, child: CircularProgressIndicator(strokeWidth: 2))
              : const Icon(Icons.upload_file),
          tooltip: '导入今日订单预演算',
        ),
      ],
      body: _loading && _items.isEmpty
          ? const Center(child: CircularProgressIndicator())
          : _items.isEmpty
              ? ListView(
                  physics: const AlwaysScrollableScrollPhysics(),
                  children: const [
                    EmptyState(
                        text: '还没有配置鲜货清单，去「规则设置」里添加今日现采商品',
                        icon: Icons.storefront_outlined),
                  ],
                )
              : ListView.builder(
                  physics: const AlwaysScrollableScrollPhysics(),
                  padding: const EdgeInsets.fromLTRB(14, 10, 14, 24),
                  itemCount: _items.length,
                  itemBuilder: (context, index) {
                    final item = _items[index];
                    return LongPressDraggable<int>(
                      data: (item['id'] as int?) ?? index,
                      feedback: Material(
                        elevation: 4,
                        borderRadius: BorderRadius.circular(12),
                        child: ConstrainedBox(
                          constraints: const BoxConstraints(maxWidth: 320),
                          child: Container(
                            width: MediaQuery.of(context).size.width - 48,
                            padding: const EdgeInsets.all(16),
                            decoration: BoxDecoration(
                              color: Colors.white,
                              borderRadius: BorderRadius.circular(12),
                            ),
                            child: Text(item['name'] ?? ''),
                          ),
                        ),
                      ),
                      childWhenDragging: Opacity(
                        opacity: 0.4,
                        child: _buildCard(item, index),
                      ),

                      child: DragTarget<int>(
                        onAcceptWithDetails: (details) {
                          final fromId = details.data;
                          final fromIndex = _items.indexWhere((e) => (e['id'] ?? -1) == fromId);
                          if (fromIndex < 0 || fromIndex == index) return;
                          setState(() {
                            final moved = _items.removeAt(fromIndex);
                            _items.insert(index, moved);
                          });
                          _saveOrder();
                        },
                        builder: (context, candidateData, rejectedData) => _buildCard(item, index),
                      ),
                    );
                  },
                ),
    );
  }

  Widget _buildCard(dynamic item, int index) {
    final stock = (item['stock'] ?? 0).toDouble();
    final avgCost = (item['avg_cost'] ?? 0).toDouble();
    return GCard(
      margin: const EdgeInsets.only(bottom: 10),
      child: Padding(
        padding: const EdgeInsets.all(14),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                const Icon(Icons.drag_indicator, color: Colors.grey),
                const SizedBox(width: 8),
                Expanded(
                  child: Text(
                    item['name'] ?? '',
                    style: const TextStyle(fontWeight: FontWeight.w600),
                  ),
                ),
                Container(
                  padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 4),
                  decoration: BoxDecoration(
                    color: const Color(0xFFEAF7FF),
                    borderRadius: BorderRadius.circular(999),
                  ),
                  child: Text(
                    item['category'] ?? '',
                    style: const TextStyle(color: Color(0xFF1989FA), fontSize: 11),
                  ),
                ),
              ],
            ),
            const SizedBox(height: 10),
            Row(
              mainAxisAlignment: MainAxisAlignment.spaceBetween,
              children: [
                Text('库存 ${_fmtNum(stock)} ${item['unit'] ?? ''}'),
                Text('均价 ¥${avgCost.toStringAsFixed(2)}/${item['unit'] ?? ''}'),
              ],
            ),
            const SizedBox(height: 4),
            Text(
              '展示顺序 ${index + 1}',
              style: const TextStyle(fontSize: 12, color: Colors.grey),
            ),
          ],
        ),
      ),
    );
  }
}
