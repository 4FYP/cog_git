# Agent-Customization Skill: Create-Skill

Purpose
-------
Provide a reusable, workspace-scoped skill that guides an agent through extracting a conversational workflow, turning it into a documented SKILL.md, and iterating with the user to finalize it.

When to use
-----------
- Converting a multi-step conversation or repeated procedure into a reusable skill.
- Capturing team-specific developer workflows for automation.

Inputs
------
- Conversation transcript or context (chat history).
- Target scope: workspace or personal (default: workspace).
- Desired output detail: checklist or full-workflow.

High-level Steps (the agent follows these)
-----------------------------------------
1. Review conversation and workspace context to detect any explicit workflow steps, decision points, and completion criteria.
2. If no clear workflow exists, prompt the user for desired outcome, scope, and output format.
3. Draft a compact SKILL.md capturing: purpose, triggers, step-by-step procedure, branching/decision logic, quality checks, examples, and maintenance notes.
4. Save the drafted SKILL.md to the workspace and present it to the user.
5. Ask focused clarifying questions about ambiguous parts and incorporate feedback.
6. Finalize the file and provide example prompts plus suggested next customizations.

Decision Points & Branching
---------------------------
- If conversation contains a clear ordered procedure -> extract steps directly.
- If only high-level intent is present -> ask the user three clarifying questions: outcome, scope, and expected fidelity.
- If the workflow has conditional branching -> model it as short bulletized branches with triggers and actions.

Quality Criteria / Completion Checks
-----------------------------------
- Each step is actionable (explicit commands or checks).
- Branches include triggering conditions and expected outcomes.
- Examples demonstrate at least one happy-path and one alternate path.
- The user confirms the final SKILL.md or supplies edits.

Example Prompts to Use This Skill
---------------------------------
- Create a workspace SKILL.md from our recent debugging conversation; produce a full-workflow.
- Extract a short checklist SKILL.md for release steps from this chat transcript.

Maintenance Notes
-----------------
- Revisit the skill after 2-4 uses to refine ambiguous steps.
- Keep short examples and one canonical prompt at the top for discoverability.

Next Steps for the User
-----------------------
1. Tell the agent whether this skill should be workspace or personal scoped.
2. Provide an example conversation or confirm the draft.
3. Ask the agent to finalize edits and register the skill in your customization files.
