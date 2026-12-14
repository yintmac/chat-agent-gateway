import unittest

from chat_agent_gateway.channels.mattermost_intent import Intent, classify


class MattermostIntentTests(unittest.TestCase):
    def test_clear_requests_to_the_recipient(self):
        samples = (
            "请你查一下这次构建报错",
            "这次构建报错了，麻烦你核对一下构建日志。",
            "方便核对一下发布安排吗？",
            "早上好，能不能请你复现 #123 的失败？",
            "请你检查小王负责的构建任务。",
            "请帮我核对 https://op.fixture.invalid/work_packages/123",
            "请你审核这份预算。",
            "看一下发布日志。",
            "Check the build logs, please.",
            "麻烦你检查这份「构建日志」里的报错。",
            "Could you check why the build failed?",
            "Please review #123 before tomorrow.",
            "Hi! Would you investigate the deployment error?",
            "The build failed. Can you check the build logs?",
            "Could you review the report Alice owns?",
            'Please check the "nightly build" logs.',
            "Could you review this PR?",
            "请你继续跟进这件事。",
            "小王说，『构建已失败』。不过，请你接手这个问题。",
            "转述小王的原话：构建失败了。现在麻烦你亲自继续跟进。",
            "转发小王的消息：构建失败了。现在，请你接手。",
            "转发小王的消息：构建失败了，但不用接手了。现在，请你接手。",
            "小王说，『但不用接手了。』接下来，请你接手。",
            "Could you keep following up on this?",
            'Alice said, "The build failed." Could you take this over?',
            "Forwarded from Alice: the build failed. But can you take over?",
            "Forwarded from Alice: the build failed, now don't take over. But can you take over?",
            "Alice said, “Now don't take over.” Could you take this over?",
        )
        for body in samples:
            with self.subTest(body=body):
                self.assertIs(classify(body), Intent.WORK)

    def test_greetings_background_negation_quotes_and_delegation(self):
        samples = (
            "早上好！",
            "早上好，#123 仅供参考。",
            "这次构建报错了，给你做背景。",
            "请你先别查这次构建报错。",
            "请你查一下这次构建报错。等等，先不用了。",
            "请你查一下这次构建报错，不过现在不用了。",
            "小王说，'请你查一下这次构建报错'。",
            "小王说，请你查一下这次构建报错。",
            "> 请你查一下这次构建报错",
            "转发一下小王的消息：构建报错了，请你查一下构建日志。",
            "示例是「这个构建失败了，请你查一下构建日志」。",
            "请让小王查一下这次构建报错。",
            "这次构建报错由小王处理，你不用跟进。",
            "小王说，请你接手这次构建报错。",
            "小王说，『请你继续跟进这个问题』。",
            "转发一下小王的消息：构建报错了。请你继续跟进这件事。",
            "转发小王的消息：构建失败了。请你接手。",
            "转发小王的消息\n构建报错了。请你继续跟进。",
            "转述后请你接手这个问题。等等，请先别接手。",
            "请你喝杯咖啡。",
            "看起来发布还顺利？",
            "核对完构建日志了。",
            "Review is complete for the release document.",
            "Good morning!",
            "FYI: the build failed. #123",
            "Please don't review #123.",
            "Please review #123. No action needed now.",
            "Please review #123, but you don't need to do it anymore.",
            'Alice said, "Could you check why the build failed?"',
            "Alice said, could you check why the build failed?",
            "Alice asked Sam, could you check why the build failed?",
            "Forwarded from Alice: Build failed, please investigate the build logs.",
            "Forwarded from Alice: The build failed. Please take over.",
            "Forwarded from Alice: the build failed, but can you take over?",
            "Please have Alice investigate the build error.",
            "Alice will handle the deployment; sharing this for context.",
            "Alice said, could you take this over?",
            "Alice says, please take over.",
            "> Could you take this over?\n> The build failed.",
            'Alice wrote, "Please follow up."',
            "Alice said, 'The build failed.' Please take over. No action needed now.",
        )
        for body in samples:
            with self.subTest(body=body):
                self.assertIsNot(classify(body), Intent.WORK)

    def test_sender_withdrawals_use_the_parsed_clause(self):
        samples = (
            ("now", "Please take over. Now don't take over."),
            ("但", "请你接手这个问题。但不用接手了。"),
            ("but", "Please take over. But don't take over."),
            ("en-no-transition", "Please take over. Don't take over."),
            ("zh-no-transition", "请你接手这个问题。不用接手了。"),
        )
        for case, body in samples:
            with self.subTest(case=case):
                self.assertIs(classify(body), Intent.OTHER)

    def test_unresolved_or_unsupported_messages(self):
        samples = (
            "",
            "构建报错？",
            "构建 #123 https://op.fixture.invalid/work_packages/123",
            "这个你看看？",
            "Can you check this?",
            "Could Alice check the build?",
            "Pouvez-vous vérifier la compilation ?",
            "请你查一下构建报错\n" + "很长的合成日志\n" * 750,
        )
        for body in samples:
            with self.subTest(body=body):
                self.assertIs(classify(body), Intent.UNCLEAR)

    def test_channel_mentions_need_a_request_addressed_to_the_recipient(self):
        tasks = (
            "@tmac 请你查一下这次构建报错。",
            "这次构建报错了，麻烦@tmac 处理 #123。",
            "@tmac，核对一下发布文档。",
            "@tmac 这个 PR 上 UAT 后，麻烦老师帮忙看看相关功能正常与否。",
            "@TMAC Could you review this PR?",
            "@lisa 检查一下流水线。@tmac 帮我复核发布文档。",
            "@tmac @lisa 还有哪些功能没有 ready，有或没有都回复一下。",
            "@lisa @tmac 大家手里还有哪些事情，哪些还在进行中，有什么 pending？",
            "这次功能上你和 @tmac 老师一起确认，结论发给我。",
            "项目任务拆分：\n* 核对工作流 #123 - @tmac @lisa\n* 发布文档 #124 - @sam",
            "1. 研发同步了进度。\n2. 测试统计可以先出一个方案，再讨论如何落地。@tmac",
        )
        reminders = (
            "@tmac 早上好！",
            "@tmac 发布通过了。",
            "@tmac 看起来发布还顺利？",
            "@lisa，请核对一下构建日志。抄送 @tmac。",
            "@lisa 请核对一下构建日志。@tmac FYI。",
            "@tmac，转发小王的消息：请你排查构建日志。",
            "@tmac 请你核对发布文档。等等，先不用了。",
            "@tmac @lisa 这次构建顺利，给大家同步一下。",
            "发布记录：\n* 流水线通过了 - @tmac",
            "任务分工：\n* 核对接口日志 - @lisa\n\n抄送 @tmac",
            "任务分工：\n* 核对接口日志 - @tmac\n\n现在先不用了。",
            "转发任务分工：\n* 核对接口日志 - @tmac",
        )
        for body in tasks:
            with self.subTest(body=body):
                self.assertIs(
                    classify(body, recipient="tmac", direct_message=False), Intent.WORK
                )
        for body in reminders:
            with self.subTest(body=body):
                self.assertIsNot(
                    classify(body, recipient="tmac", direct_message=False), Intent.WORK
                )
