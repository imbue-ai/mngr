The Updates tab follows updates that a workspace's template runs as recurrences of one "Updates" chat, where every update shows under the same chat name.

- The Updates tab ties a running update to its row by the recurrence id the workspace reports for it, so a later update in the Updates chat, or that later update's run record, is never taken for the row's own. A workspace whose template reports no recurrence id, and an update in a chat of its own, are matched by the chat's name or id as before.

- "Update now" refused because the Updates chat is busy with your own conversation says "The Updates chat is busy. Try again once it is idle.", one refused because another update is already being started says "An update is already starting in this workspace.", and one the Updates chat did not answer in time says "The Updates chat did not answer in time. Try again; if the update did start, it will show here."; none offers to report a bug.

- A scheduled update skipped because the Updates chat was in use says "The Updates chat was in use, so the update did not start during the last quiet hours." The tab reads a skip's reason from the schedule's open `last_skip_code`, so a reason only a newer template knows shows "The last quiet hours passed without the update starting." instead of nothing; a workspace that does not send `last_skip_code` is read as before.
