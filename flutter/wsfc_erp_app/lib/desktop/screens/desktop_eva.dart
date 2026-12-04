import 'package:flutter/material.dart';
import 'package:solar_icons/solar_icons.dart';

import '../../providers/auth_provider.dart';
import '../../services/api_service.dart';
import '../desktop_style.dart';
import '../widgets/desktop_motion.dart';
import '../widgets/desktop_ui.dart';
import '../widgets/ws_card.dart';

/// 桌面端「待办中心」：聚合聚水潭（JST）自动出库待办与京麦 POP 待办。
/// AI 识别待办由工作台的 AI 录入确认框直接处理；这里的重动作跳设置页。
class DesktopEvaScreen extends StatefulWidget {
  const DesktopEvaScreen({
    super.key,
    required this.auth,
    required this.onNavigate,
  });

  final AuthProvider auth;
  final void Function(String route) onNavigate;

  @override
  State<DesktopEvaScreen> createState() => _DesktopEvaScreenState();
}

class _DesktopEvaScreenState extends State<DesktopEvaScreen> {
  bool _loading = true;
  String? _error;
  Map<String, dynamic> _jst = const {};
  Map<String, dynamic> _pop = const {};

  @override
  void initState() {
    super.initState();
    _load();
  }

  Future<void> _load() async {
    setState(() {
      _loading = true;
      _error = null;
    });
    try {
      final res = await Future.wait([
        ApiService.jstPending(),
        ApiService.popAutoSettings(),
      ]);
      if (!mounted) return;
      setState(() {
        _jst = (res[0] as Map).cast<String, dynamic>();
        _pop = (res[1] as Map).cast<String, dynamic>();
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

  List<Map<String, dynamic>> _tasks(Map<String, dynamic> src) {
    final rows = src['tasks'] ?? src['pending'];
    if (rows is! List) return const [];
    return [
      for (final t in rows)
        if (t is Map) t.cast<String, dynamic>(),
    ];
  }

  @override
  Widget build(BuildContext context) {
    final jstTasks = _tasks(_jst);
    final popTasks = _tasks(_pop);
    final jstCount = wsI(_jst['count']) == 0 ? jstTasks.length : wsI(_jst['count']);
    final popCount =
        wsI(_pop['pending_count']) == 0 ? popTasks.length : wsI(_pop['pending_count']);
    return DesktopPage(
      title: '待办中心',
      subtitle: '聚合聚水潭自动出库与京麦 POP 待办；按紧急程度处理，处理完列表自动减少。',
      actions: [
        DesktopButton(
          label: '刷新',
          icon: SolarIconsOutline.refresh,
          small: true,
          onPressed: _load,
        ),
      ],
      body: DesktopStateView(
        loading: _loading,
        error: _error,
        onRetry: _load,
        loadingText: '正在读取待办…',
        child: ListView(
          padding: EdgeInsets.zero,
          children: [
            DesktopRise(
              index: 0,
              child: WsCard(
                child: Wrap(
                  spacing: 12,
                  runSpacing: 12,
                  children: [
                    _stat('聚水潭待办', '$jstCount 条', WsTokens.primary),
                    _stat('京麦 POP 待办', '$popCount 条', WsTokens.amber),
                    Container(
                      padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 10),
                      child: Text(
                        '分仓：${wsS(_jst['warehouse_name'], fallback: _pop['warehouse_name'])}',
                        style: const TextStyle(fontSize: 12.5, color: WsTokens.mutedLight),
                      ),
                    ),
                  ],
                ),
              ),
            ),
            DesktopRise(
              index: 1,
              child: _taskCard(
                title: '聚水潭自动出库待办',
                subtitle: '商品资料待补全 / 需要验证码 / 导出失败，补选关联后可重新匹配或放行。',
                tasks: jstTasks,
                emptyText: '聚水潭暂无待办',
              ),
            ),
            DesktopRise(
              index: 2,
              child: _taskCard(
                title: '京麦 POP 待办',
                subtitle: '平台商品未关联 / 多仓命中 / 需要人工确认的单据。',
                tasks: popTasks,
                emptyText: '京麦 POP 暂无待办',
              ),
            ),
          ],
        ),
      ),
    );
  }

  Widget _taskCard({
    required String title,
    required String subtitle,
    required List<Map<String, dynamic>> tasks,
    required String emptyText,
  }) {
    return WsCard(
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          WsCardHead(
            title: '$title（${tasks.length}）',
            icon: SolarIconsOutline.inbox,
            trailing: DesktopButton(
              label: '去设置处理',
              small: true,
              onPressed: () => widget.onNavigate('/settings'),
            ),
          ),
          Padding(
            padding: const EdgeInsets.only(bottom: 10),
            child: Text(subtitle,
                style: const TextStyle(fontSize: 12, color: WsTokens.mutedLight)),
          ),
          if (tasks.isEmpty)
            Padding(
              padding: const EdgeInsets.symmetric(vertical: 16),
              child: Text(emptyText,
                  style: const TextStyle(fontSize: 12.5, color: WsTokens.mutedLight)),
            )
          else
            for (final t in tasks)
              Container(
                margin: const EdgeInsets.only(bottom: 8),
                padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 10),
                decoration: BoxDecoration(
                  color: WsTokens.bgLight,
                  borderRadius: BorderRadius.circular(WsTokens.radius),
                  border: Border.all(color: WsTokens.borderLighter),
                ),
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Row(
                      children: [
                        DesktopTag(wsS(t['type'], fallback: '待办'), color: DesktopTag.unpaid),
                        const SizedBox(width: 8),
                        Text(wsS(t['created_at']),
                            style: const TextStyle(
                                fontSize: 11.5, color: WsTokens.mutedLight)),
                      ],
                    ),
                    const SizedBox(height: 4),
                    Text(
                      wsS(t['reason'], fallback: wsS(t['message'], fallback: '需要处理')),
                      style: const TextStyle(fontSize: 13, color: WsTokens.ink),
                    ),
                    if (wsS(t['message']).isNotEmpty && wsS(t['message']) != wsS(t['reason']))
                      Padding(
                        padding: const EdgeInsets.only(top: 3),
                        child: Text(wsS(t['message']),
                            style: const TextStyle(
                                fontSize: 12, color: WsTokens.mutedLight, height: 1.5)),
                      ),
                  ],
                ),
              ),
        ],
      ),
    );
  }

  Widget _stat(String label, String value, Color color) {
    return Container(
      width: 180,
      padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 10),
      decoration: BoxDecoration(
        color: color.withValues(alpha: 0.08),
        borderRadius: BorderRadius.circular(WsTokens.radius),
        border: Border.all(color: WsTokens.borderLight),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(label, style: const TextStyle(fontSize: 11.5, color: WsTokens.mutedLight)),
          const SizedBox(height: 4),
          Text(value,
              style: TextStyle(fontSize: 16, fontWeight: FontWeight.w700, color: color)),
        ],
      ),
    );
  }
}
