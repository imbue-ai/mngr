# Files

Understanding this behavior corpus calls for the behaviors skill; consult it when reading this file.

*Files* is the app a workspace's files are browsed and opened in.
It is part of every workspace, and a user meets it as a window on the workspace's desktop.
The terms *workspace* and *app* are defined in the [workspace glossary](../../docs/workspace/glossary.md).
Files belongs to the workspace rather than to the desktop client, so this folder specifies an app inside the workspace, where the rest of this corpus specifies the client around it.

## How this folder states what Files does

A file's *view page* is the page Files shows a file on when the file is opened to be seen or heard rather than edited.
A *file type* is a kind of file that Files tells apart from other kinds, and each feature of this folder holds the file types of one broader kind, such as pictures.
A scenario that names a file type states what Files does for a file of that type, and sets no limit on what else Files does with it.
Nothing follows from an absence: what no unit of this folder states is left unspecified, and Files may do it or not.
A limit on what Files does is a behavior in its own right, and holds only where a unit states it outright.

## Out of scope for this folder

- How Files tells file types apart, and what draws each one.
- What a view page offers beyond showing the file's content.
