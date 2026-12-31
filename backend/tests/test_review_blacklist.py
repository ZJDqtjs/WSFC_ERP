"""专家团评审黑名单：配置归一化与微信群名匹配。"""
import unittest

from app import ai_consensus as consensus


class ReviewBlacklistTests(unittest.TestCase):
    def test_normalize_blacklist_groups(self):
        self.assertEqual(
            consensus.normalize_blacklist_groups([" 云南好物清芹采购 ", "云南好物清芹采购", "", "供货群A"]),
            ["云南好物清芹采购", "供货群A"],
        )
        self.assertEqual(
            consensus.normalize_blacklist_groups("甲群, 乙群\n甲群；丙群"),
            ["甲群", "乙群", "丙群"],
        )
        self.assertEqual(consensus.normalize_blacklist_groups(None), [])

    def test_matched_blacklist_group(self):
        cfg = {"blacklist_groups": ["云南好物清芹采购"]}
        # 完全一致 / 群名包含关键词 / 关键词含空格 都命中
        self.assertEqual(consensus.matched_blacklist_group("云南好物清芹采购", "", cfg), "云南好物清芹采购")
        self.assertEqual(consensus.matched_blacklist_group("云南好物清芹采购群", "", cfg), "云南好物清芹采购")
        self.assertEqual(consensus.matched_blacklist_group("云南好物 清芹采购", "", cfg), "云南好物清芹采购")
        # 非黑名单群不命中
        self.assertEqual(consensus.matched_blacklist_group("包装材料采购群", "", cfg), "")
        self.assertEqual(consensus.matched_blacklist_group("", "", cfg), "")

    def test_blacklist_default_config_has_group(self):
        cfg = consensus.get_auto_review_config()
        self.assertIn("云南好物清芹采购", cfg["blacklist_groups"])


if __name__ == "__main__":
    unittest.main()