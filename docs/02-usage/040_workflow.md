# The Project Workflow

Serena uses a project-based workflow.
A **project** is simply a directory on your filesystem that contains code and other files
that you want Serena to work with.

Assuming that you have project you want to work with (which may initially be empty),
setting up a project with Serena typically involves the following steps:

1. **Project creation**: Configuring project settings for Serena (and indexing the project, if desired)
2. **Project activation**: Making Serena aware of the project you want to work with
3. **Onboarding**: Getting Serena familiar with the project (creating memories)
4. **Working on coding tasks**: Using Serena to help you with actual coding tasks in the project

(project-creation-indexing)=
## Project Creation

Project creation is the process of defining fundamental project settings that are relevant to Serena's operation.

You can create a project either  
 * explicitly, using the project creation command (see below), or
 * implicitly, by just activating a directory as a project while already in a conversation; this will use default settings for your project (skip to the next section).

### Explicit Project Creation

To explicitly create a project, use the following command while in the project directory:

    serena project create [options] [project directory]

 * The project directory defaults to the current directory if not specified.
 * For an existing project, the programming languages will be detected based on
   the source files present, and the main language will be activated automatically.
   If multiple languages are detected, you will be prompted whether you want to enable them.  
 * For an empty project, you can optionally specify one or more languages
   to be activated explicitly via the `--language` parameter
   (e.g. `--language python --language typescript`).
 * You can optionally specify a custom project name with `--name my-name`.
 * You can immediately index the project after creation with `--index`.

(project-config)=
## Project Configuration

After creation, you can adjust the project settings in the generated `.serena/project.yml` file
within the project directory.

The file allows you to configure ...
  * the name by which you want to refer to the project (relevant when telling the LLM to dynamically activate the project)
  * the set of built-in language servers and explicitly registered external adapters for which servers are spawned
    (not relevant when using the JetBrains plugin). External adapter IDs become available after their Python package is installed;
    see [External Language Server Adapters](../03-special-guides/external_language_server_registration.md).
    The [Dashboard](060_dashboard) can dynamically add or remove built-in language servers and installed, registered external
    adapters while Serena is running. It does not install adapter packages or offer unregistered adapter IDs.
  * the [language backend](per-project-language-backend) to use for this project (overriding the global setting)
  * the encoding used in source files
  * ignore rules
  * write access
  * the list of workspace folders to be processed by language servers (when using the LSP backend)
  * an initial prompt that shall be passed to the LLM whenever the project is activated
  * a shell command to run upon project activation (prior to language backend initialisation)
  * the set of tools and modes to use for the project
  * and some other settings.

For detailed information on the parameters and possible settings, see the 
[template file](https://github.com/oraios/serena/blob/main/src/serena/resources/project.template.yml).

:::{note}
Many settings in project.yml *extend* or *override* settings in [Serena's global configuration](global-config).
So use the project configuration specifically for aspects that apply only to the particular project.
:::

**Local Overrides**. The `project.yml` file is intended to be versioned together with the project.
You can specify local overrides for the settings in a `project.local.yml` file in the same directory
(which, by default, is ignored by git). 
Any keys defined therein will override the respective key in `project.yml`.

(indexing)=
## Indexing

:::{note}
Indexing is not a relevant operation when using the JetBrains plugin, as indexing is handled by the IDE.
:::

Especially for larger project, it can be advisable to index the project after creation, pre-caching 
symbol information provided by the language server(s). This will avoid delays during the first tool invocation
that requires symbol information.

While in the project directory, run this command:
   
    serena project index

Indexing has to be called only once. During regular usage, Serena will automatically update the index whenever files change.

(project-activation)=
## Project Activation
   
Project activation makes Serena aware of the project you want to work with.
You can either choose to do this
 * while in a conversation, by telling the LLM to activate a project, e.g.,
       
      * "Activate the project /path/to/my_project" (for first-time activation with auto-creation)
      * "Activate the project my_project"
   
   Note that this option requires the `activate_project` tool to be active, 
   which it isn't in single-project [contexts](contexts) like `ide` or `claude-code` *if* a project is provided at startup.
   (The tool is deactivated, because we assume that in these contexts, user will only work on the single, open project and have
   no need to switch it.)

 * when the MCP server starts, by passing the project path or name as a command-line argument
   (e.g. when using a single-project mode like `ide` or `claude-code`): `--project <path|name>`

When working with the JetBrains plugin, be sure to have the same project folder open as a project in your IDE,
i.e. the folder that is activated in Serena should correspond to the root folder of the project in your IDE.

## Onboarding & Memories

By default, Serena will perform an **onboarding process** when
it is started for the first time for a project.
The goal of the onboarding is for Serena to get familiar with the project
and to store memories, which it can then draw upon in future interactions.

In general, **memories** provide a way for Serena to store and retrieve 
information about the project, relevant conventions, and other relevant aspects.
Memories may reference each other using the `` `mem:NAME` `` convention; references
are kept in sync across renames, and a `serena memories check` command is available
to report stale references.

During the first onboarding, Serena seeds a `memory_maintenance` memory describing the
conventions (style, references) that subsequent memories should follow, and the
agent is instructed to read it before writing any project-specific memories.

For more information on this, including the target memory layout, the `mem:` reference
convention, the `serena memories` CLI subcommands, and how to manage or disable these
features, see [Memories & Onboarding](045_memories).


## Preparing Your Project

When using Serena to work on your project, it can be helpful to follow a few best practices.

### Structure Your Codebase

Serena uses the code structure for finding, reading and editing code. This means that it will
work well with well-structured code but may perform poorly on fully unstructured one (like a "God class"
with enormous, non-modular functions).

Furthermore, for languages that are not statically typed, the use of type annotations (if supported) 
are highly beneficial.

### Start from a Clean State

It is best to start a code generation task from a clean git state. Not only will
this make it easier for you to inspect the changes, but also the model itself will
have a chance of seeing what it has changed by calling `git diff` and thereby
correct itself or continue working in a followup conversation if needed.

### Use Platform-Native Line Endings

**Important**: since Serena will write to files using the system-native line endings
and it might want to look at the git diff, it is important to
set `git config core.autocrlf` to `true` on Windows.
With `git config core.autocrlf` set to `false` on Windows, you may end up with huge diffs
due to line endings only. 
It is generally a good idea to globally enable this git setting on Windows:

```shell
git config --global core.autocrlf true
```

### Logging, Linting, and Automated Tests

Serena can successfully complete tasks in an _agent loop_, where it iteratively
acquires information, performs actions, and reflects on the results.
However, Serena cannot use a debugger; it must rely on the results of program executions,
linting results, and test results to assess the correctness of its actions.
Therefore, software that is designed to meaningful interpretable outputs (e.g. log messages)
and that has a good test coverage is much easier to work with for Serena.

We generally recommend to start an editing task from a state where all linting checks and tests pass.

## Multiple Projects, Multiple Agents

There are several ways in which you might want to work with multiple projects simultaneously.

### A Single Agent Working on Multiple Projects Simultaneously

To enable an agent to conveniently access multiple projects, there are two main approaches:
* If the projects are strongly related, create a **monorepo folder** that contains all the projects as sub-folders, and open that monorepo folder as a project in Serena.
* Enable Serena's **features for accessing external projects**, allowing Serena to access secondary projects while a primary project remains activated

#### Monorepos

If fulfilling a task requires a single agent to edit code in multiple projects, a convenient approach is to create a **monorepo folder**,
i.e. a folder that contains all the projects as sub-folders, and open that monorepo folder as a project in Serena.
You may also use symbolic links to create a monorepo folder if the projects are located in different places on your filesystem.

If several languages are used across the projects, specify all of them as needed when using the LSP backend;
For JetBrains mode, make sure that your IDE is configured to work with all the languages used across the projects (e.g. by installing the respective language plugins).

(query-projects)=
#### Accessing External Projects

If, while working on a project, you want Serena to be able to access another Serena project (e.g. a library or otherwise related project), 
this can be enabled via Serena's dedicated **external project access methods**:

  * When using the [REPL interface](agent-interfaces) (strongly recommended!), this functionality is provided by the `ext` facade.
    You can enable it through [modes](modes):
      * Enable mode `ext-full` to give agents full access to external projects.
      * Enable mode `ext-readonly` to give agents read-only access to external projects.
    
    The agent can then write code like this:
    ```python
    with ext.project_context("my-other-project"):    
        lsp.find_symbol("Configuration")  # finds class Configuration in the other project
    ```

  * When using the legacy tools interface, this functionality is provided by the `query_project` tool (alongside `list_queryable_projects`).
    It provides read-only access and can be enabled through [mode](modes) `query_projects`.

The project to be accessed must be known to Serena (i.e. a Serena project must have been created as described above).

Depending on the language backend being used, the management of resources for external projects varies:

* When using the JetBrains backend, make sure that every project for which you want symbolic queries to work is open in an IDE instance. 
* When using the LSP backend, executing symbolic tools requires that Serena's **Project Server** be started,
  which will automatically spawn the necessary language servers for the projects that are accessed.

  To start the server, run

      serena start-project-server


(shared-mode)=
### Multiple Agents Accessing a Single Project/Serena Instance

By default, every agent session starts its own instance of Serena, including its own language servers.
If you regularly have several sessions open in the same project, you can have them share a single instance, which saves
memory and spares all but the first session the start of the language servers.
Simply add the `--shared` option to the launch command in your client's configuration, e.g. in `.mcp.json` for Claude Code:

```json
{
  "mcpServers": {
    "serena": {
      "command": "serena",
      "args": ["start-mcp-server", "--context", "claude-code", "--project-from-cwd", "--shared"]
    }
  }
}
```

There is nothing to start or stop manually:
  * The first session starts the shared server, and further sessions connect to it.
  * The server stops 10 minutes after the last session has ended.
  * If the server is lost (e.g. because you have shut it down via the dashboard), calls running at that moment fail, and
    the next call in any of the sessions starts a new server.
  * A server that has been frozen for a minute, e.g. by a regular expression with excessive backtracking, ends by itself and is
    replaced in the same way.

**What is shared.** Sessions share a server only if it would be the same for each of them, i.e. if they use the same
project folder, the same build of Serena, the same command-line options and the same configuration files.
A session that is started after you have changed the configuration or updated Serena therefore gets a new server, while
existing sessions continue to use the old one.
A git worktree is a project folder of its own.

**When Serena runs unshared.** If sharing is not possible, Serena runs as it does without the option and logs a warning.
This applies
  * on Windows,
  * if there is no project at startup,
  * in contexts which allow switching projects (e.g. `codex` and `desktop-app`),
  * if other projects can be accessed, i.e. if [access to external projects](query-projects) is enabled or the `fixed_tools`
    setting contains `activate_project`,
  * if the path of Serena's home directory is very long,
  * if the shared server cannot be started.

If the warning does not state the reason, you can find it in the log files, which are in the folder `logs` within Serena's home
directory. The shared server has a log file of its own.

**Limitations.**
  * Tool calls are executed one at a time, and the time a call spends waiting for the calls of other sessions counts towards
    the tool timeout (`tool_timeout`, 240 seconds by default). A call that times out while waiting is not executed.
  * The server keeps the environment (`PATH`, virtual environment, tokens, etc.) of the session that has started it.
  * The server reads the `.gitignore` files and runs the `activation_command` only when it starts. For changes to take effect
    in new sessions as well, shut it down via the dashboard.
  * When a session ends, the calls it has already issued are still executed.
  * A call that times out while it is being executed continues in the background, and the next call, which may be
    another session's, starts nonetheless.
  * Requests that are still being processed when the client closes its output stream are not answered. This only concerns
    non-interactive use, i.e. piping requests into Serena.
  * Variables defined in the [REPL](agent-interfaces) are lost when the server is replaced.
  * The very first session in a new project may not be shared with the second one, because Serena creates the project's
    configuration file in the first session.
  * A server that replaces a lost one uses the current configuration, even if it has changed since the sessions were started.
    If you restore the previous configuration while these sessions are still open, new sessions will share this server as well,
    although its configuration is no longer the current one. Shut it down via the dashboard in this case; the server that
    replaces it uses the current configuration.

**Alternative: HTTP mode.** On Windows, or if you want to control the server yourself, you can
[start the Serena MCP server in HTTP mode](streamable-http) and connect all client agents to the same HTTP endpoint.
The agents will then also share the resources of the single Serena instance.

### Multiple Agents Working on Different Projects

For this use case, simply run a separate instance of Serena for each project, which naturally
occurs when Serena is started by the MCP client in stdio mode.