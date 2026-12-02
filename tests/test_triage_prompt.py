import json
import re
import unittest

from app.agent.prompt import SYSTEM_PROMPT
from app.agent.state import TriageOutput
from app.agent.nodes import normalize_triage


class TriagePromptTests(unittest.TestCase):
    def test_sender_address_does_not_reduce_content_priority(self):
        self.assertIn(
            "A fake-looking, unfamiliar, malformed, or suspicious sender address "
            "does not make important content LOW priority.",
            SYSTEM_PROMPT,
        )
        self.assertIn(
            "choose MEDIUM rather than defaulting to LOW",
            SYSTEM_PROMPT,
        )
        self.assertIn(
            "independent of the sender address",
            TriageOutput.model_fields["priority"].description,
        )

    def test_prompt_example_matches_structured_triage_schema(self):
        match = re.search(r"Return:\s*(\{\{.*?\}\})", SYSTEM_PROMPT, re.DOTALL)
        self.assertIsNotNone(match)
        output = json.loads(match.group(1).replace("{{", "{").replace("}}", "}"))

        self.assertEqual(set(output), {"category", "priority"})
        TriageOutput.model_validate(output)

    def test_action_required_cannot_be_downgraded_to_low(self):
        category, priority = normalize_triage(
            "vendor@example.com",
            "Please approve the attached request",
            "A decision is required before the vendor proceeds.",
            "ACTION_REQUIRED",
            "LOW",
        )
        self.assertEqual(category, "ACTION_REQUIRED")
        self.assertEqual(priority, "MEDIUM")

    def test_deadline_or_security_signal_promotes_priority_to_high(self):
        for subject, body in (
            ("Payment is due tomorrow", "Please submit payment by tomorrow."),
            ("Security alert", "Your account password was reset from a new device."),
        ):
            _, priority = normalize_triage(
                "alerts@example.com",
                subject,
                body,
                "ACTION_REQUIRED",
                "LOW",
            )
            self.assertEqual(priority, "HIGH")

    def test_spam_and_promotional_content_remain_low(self):
        category, priority = normalize_triage(
            "offers@example.com",
            "Limited time offer",
            "Claim now with this promotional link.",
            "INFORMATIONAL",
            "HIGH",
        )
        self.assertEqual(category, "SPAM")
        self.assertEqual(priority, "LOW")

    def test_model_failure_uses_subject_and_body_evidence(self):
        category, priority = normalize_triage(
            "hr@company.example",
            "Interview availability",
            "Are you available for a 45-minute interview next Monday at 3 PM?",
            None,
            None,
        )
        self.assertEqual(category, "MEETING_REQUEST")
        self.assertEqual(priority, "MEDIUM")


if __name__ == "__main__":
    unittest.main()
