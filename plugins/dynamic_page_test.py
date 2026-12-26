"""Reference plugin exercising Native JSON UI Schema 2.0.0 components and actions."""

from json import JSONDecodeError

from fastapi import APIRouter, Query, Request, Security
from fastapi.responses import JSONResponse, PlainTextResponse

from bedrock_server_manager import (
    PluginBase,
    UserResponse,
    app_event,
    require_permissions,
)


class DynamicPageTestPlugin(PluginBase):
    """Reference plugin exercising Native JSON UI Schema 2.0.0 components and actions."""

    version = "2.0.0"
    permissions = []
    description = (
        "Reference plugin exercising Native JSON UI Schema 2.0.0 components and actions."
    )
    author = "dmedina559"
    name = "Dynamic Page Test"
    categories = ["developer", "examples"]

    http_permissions = [
        ("manage", "Manage dynamic page test UI", ["admin"]),
    ]

    @app_event("on_load")
    async def plugin_loaded(self, **kwargs):
        self._http_scopes = [f"plugin:{self._plugin_id}:manage"]
        self.router = APIRouter(
            prefix="/api/dynamic_page_test",
            tags=["Dynamic Page Test Plugin"],
        )
        self._define_routes()
        self.logger.debug("Plugin '%s' v%s loaded.", self.name, self.version)

    def _define_routes(self):
        @self.router.get(
            "/ui",
            operation_id="dynamic_page_test_ui",
            response_class=JSONResponse,
            name="Dynamic Page Test UI",
            summary="Test Native JSON UI Schema 2.0.0 Components",
            tags=["plugin-json-ui"],
        )
        async def get_test_ui(
            tab: int = Query(0, ge=0, le=3),
            current_user: UserResponse = Security(
                require_permissions, scopes=self._http_scopes
            ),
        ):
            return JSONResponse(
                headers={"Cache-Control": "no-store"},
                content={
                    "title": "Dynamic Page Component Test",
                    "description": (
                        "Exercises Native JSON UI Schema 2.0.0 layout, input, display, "
                        "monitoring, conditional rules, and action chaining."
                    ),
                    "websocketSubscriptions": ["server_log:{server}"],
                    "initialValues": {
                        "text_input": "",
                        "select_input": "a",
                        "notes_input": "",
                        "slider_input": 50,
                        "switch_input": True,
                        "checkbox_input": False,
                    },
                    "body": {
                        "type": "Tabs",
                        "props": {
                            "activeTab": tab,
                            "onTabChangeAction": {
                                "type": "navigate",
                                "dynamicParam": "tab",
                            },
                        },
                        "children": [
                            {
                                "type": "Tab",
                                "props": {"label": "Form Inputs", "id": 0},
                                "children": [
                                    {
                                        "type": "Card",
                                        "props": {
                                            "title": "Basic Inputs & Validation",
                                            "icon": "Edit",
                                        },
                                        "children": [
                                            {
                                                "type": "Input",
                                                "props": {
                                                    "id": "text_input",
                                                    "placeholder": "Enter a value...",
                                                    "label": "Text Field",
                                                    "helpText": "Bound to formState.text_input.",
                                                },
                                            },
                                            {
                                                "type": "Select",
                                                "props": {
                                                    "id": "select_input",
                                                    "label": "Select Option",
                                                    "options": [
                                                        {
                                                            "label": "Option A",
                                                            "value": "a",
                                                        },
                                                        {
                                                            "label": "Option B",
                                                            "value": "b",
                                                        },
                                                    ],
                                                },
                                            },
                                            {
                                                "type": "Textarea",
                                                "props": {
                                                    "id": "notes_input",
                                                    "label": "Notes",
                                                    "rows": 3,
                                                    "placeholder": "Multi-line notes...",
                                                },
                                            },
                                            {
                                                "type": "Slider",
                                                "props": {
                                                    "id": "slider_input",
                                                    "label": "Threshold",
                                                    "min": 0,
                                                    "max": 100,
                                                    "step": 5,
                                                    "unit": "%",
                                                },
                                            },
                                            {
                                                "type": "Row",
                                                "props": {"gap": "10px"},
                                                "children": [
                                                    {
                                                        "type": "Button",
                                                        "props": {
                                                            "label": "Submit Form",
                                                            "icon": "Check",
                                                            "variant": "primary",
                                                            "onClickAction": [
                                                                {
                                                                    "type": "api_call",
                                                                    "endpoint": "/api/dynamic_page_test/submit",
                                                                    "includeFormState": True,
                                                                },
                                                                {
                                                                    "type": "toast",
                                                                    "message": "Form submitted",
                                                                    "variant": "success",
                                                                },
                                                            ],
                                                        },
                                                    },
                                                    {
                                                        "type": "Button",
                                                        "props": {
                                                            "label": "Fill Preset",
                                                            "icon": "Wrench",
                                                            "variant": "secondary",
                                                            "onClickAction": {
                                                                "type": "set_field",
                                                                "fields": {
                                                                    "text_input": "Demo Value",
                                                                    "select_input": "b",
                                                                    "slider_input": 80,
                                                                },
                                                            },
                                                        },
                                                    },
                                                    {
                                                        "type": "Button",
                                                        "props": {
                                                            "label": "Reset",
                                                            "icon": "RotateCcw",
                                                            "variant": "secondary",
                                                            "onClickAction": [
                                                                {"type": "reset_form"},
                                                                {
                                                                    "type": "toast",
                                                                    "message": "Form reset to defaults",
                                                                    "variant": "info",
                                                                },
                                                            ],
                                                        },
                                                    },
                                                ],
                                            },
                                        ],
                                    },
                                    {
                                        "type": "Card",
                                        "props": {
                                            "title": "Conditional Rules (visibleIf / disabledIf)",
                                            "icon": "Settings",
                                        },
                                        "children": [
                                            {
                                                "type": "Switch",
                                                "props": {
                                                    "id": "switch_input",
                                                    "label": "Enable Conditional Details",
                                                    "defaultChecked": True,
                                                },
                                            },
                                            {
                                                "type": "Alert",
                                                "props": {
                                                    "variant": "info",
                                                    "title": "Conditional Alert",
                                                    "message": (
                                                        "This Alert is only visible when "
                                                        "the toggle above is enabled."
                                                    ),
                                                    "visibleIf": {
                                                        "field": "switch_input",
                                                        "equals": True,
                                                    },
                                                },
                                            },
                                            {
                                                "type": "Checkbox",
                                                "props": {
                                                    "id": "checkbox_input",
                                                    "label": "Unlock confirmation button",
                                                },
                                            },
                                            {
                                                "type": "Button",
                                                "props": {
                                                    "label": "Run Confirmed Action",
                                                    "icon": "Shield",
                                                    "variant": "danger",
                                                    "disabledIf": {
                                                        "not": {
                                                            "field": "checkbox_input",
                                                            "equals": True,
                                                        }
                                                    },
                                                    "onClickAction": {
                                                        "type": "toast",
                                                        "message": "Confirmed action ran!",
                                                        "variant": "success",
                                                        "confirm": {
                                                            "title": "Proceed with test action?",
                                                            "message": "Demonstrates the confirm dialog.",
                                                            "confirmLabel": "Proceed",
                                                            "variant": "danger",
                                                        },
                                                    },
                                                },
                                            },
                                        ],
                                    },
                                ],
                            },
                            {
                                "type": "Tab",
                                "props": {"label": "Display & Data", "id": 1},
                                "children": [
                                    {
                                        "type": "Card",
                                        "props": {
                                            "title": "Status, Tags & Key-Value",
                                            "icon": "Info",
                                        },
                                        "children": [
                                            {
                                                "type": "Row",
                                                "props": {"gap": "12px"},
                                                "children": [
                                                    {
                                                        "type": "StatusIndicator",
                                                        "props": {
                                                            "status": "running",
                                                            "text": "Healthy",
                                                        },
                                                    },
                                                    {
                                                        "type": "Badge",
                                                        "props": {
                                                            "content": "Schema 2.0.0",
                                                            "variant": "success",
                                                        },
                                                    },
                                                    {
                                                        "type": "Badge",
                                                        "props": {
                                                            "content": "Demo",
                                                            "variant": "warning",
                                                        },
                                                    },
                                                ],
                                            },
                                            {
                                                "type": "TagList",
                                                "props": {
                                                    "tags": [
                                                        "native-ui",
                                                        {
                                                            "label": "validated",
                                                            "variant": "success",
                                                        },
                                                        {
                                                            "label": "websocket",
                                                            "variant": "info",
                                                        },
                                                    ]
                                                },
                                            },
                                            {
                                                "type": "ProgressBar",
                                                "props": {
                                                    "label": "Sample Progress",
                                                    "value": 72,
                                                    "max": 100,
                                                    "variant": "primary",
                                                },
                                            },
                                            {
                                                "type": "KeyValueList",
                                                "props": {
                                                    "items": [
                                                        {
                                                            "label": "Plugin",
                                                            "value": self.name,
                                                        },
                                                        {
                                                            "label": "Version",
                                                            "value": self.version,
                                                            "monospace": True,
                                                        },
                                                        {
                                                            "label": "Viewer",
                                                            "value": current_user.username,
                                                        },
                                                    ]
                                                },
                                            },
                                            {
                                                "type": "CopyField",
                                                "props": {
                                                    "label": "Sample Token (Masked)",
                                                    "value": "bsm-demo-secret-value",
                                                    "secret": True,
                                                },
                                            },
                                            {
                                                "type": "CodeBlock",
                                                "props": {
                                                    "title": "Example Code",
                                                    "content": "print('Hello from BSM Schema 2.0.0')\nreturn True",
                                                },
                                            },
                                            {
                                                "type": "Row",
                                                "props": {"gap": "12px"},
                                                "children": [
                                                    {
                                                        "type": "Link",
                                                        "props": {
                                                            "label": "Visit Documentation",
                                                            "href": "https://bedrock-server-manager.readthedocs.io/",
                                                            "target": "_blank",
                                                            "icon": "ExternalLink",
                                                        },
                                                    },
                                                    {
                                                        "type": "FileDownload",
                                                        "props": {
                                                            "label": "Download Sample",
                                                            "endpoint": "/api/dynamic_page_test/sample.txt",
                                                            "filename": "bsm-sample.txt",
                                                            "variant": "secondary",
                                                        },
                                                    },
                                                ],
                                            },
                                        ],
                                    },
                                    {
                                        "type": "Card",
                                        "props": {
                                            "title": "Table & Empty State",
                                            "icon": "Database",
                                        },
                                        "children": [
                                            {
                                                "type": "Table",
                                                "props": {
                                                    "headers": [
                                                        "Component",
                                                        "Category",
                                                        "Status",
                                                    ],
                                                    "rows": [
                                                        [
                                                            "Grid",
                                                            "Layout",
                                                            {
                                                                "type": "Badge",
                                                                "props": {
                                                                    "content": "Supported",
                                                                    "variant": "success",
                                                                },
                                                            },
                                                        ],
                                                        [
                                                            "Table",
                                                            "Display",
                                                            {
                                                                "type": "Badge",
                                                                "props": {
                                                                    "content": "Supported",
                                                                    "variant": "success",
                                                                },
                                                            },
                                                        ],
                                                    ],
                                                },
                                            },
                                            {"type": "Divider"},
                                            {
                                                "type": "EmptyState",
                                                "props": {
                                                    "icon": "Folder",
                                                    "title": "Example Empty State",
                                                    "description": "Use EmptyState when a list or selection has no items.",
                                                },
                                            },
                                        ],
                                    },
                                ],
                            },
                            {
                                "type": "Tab",
                                "props": {"label": "Interactive", "id": 2},
                                "children": [
                                    {
                                        "type": "Card",
                                        "props": {
                                            "title": "Accordion, Modal & Copy",
                                            "icon": "Play",
                                        },
                                        "children": [
                                            {
                                                "type": "Accordion",
                                                "props": {"title": "More Details"},
                                                "children": [
                                                    {
                                                        "type": "Text",
                                                        "props": {
                                                            "content": "This content is collapsed by default inside an accordion."
                                                        },
                                                    }
                                                ],
                                            },
                                            {"type": "Divider"},
                                            {
                                                "type": "Row",
                                                "props": {"gap": "10px"},
                                                "children": [
                                                    {
                                                        "type": "Button",
                                                        "props": {
                                                            "label": "Open Modal",
                                                            "icon": "ExternalLink",
                                                            "variant": "primary",
                                                            "onClickAction": {
                                                                "type": "open_modal",
                                                                "modalId": "test_modal",
                                                            },
                                                        },
                                                    },
                                                    {
                                                        "type": "Button",
                                                        "props": {
                                                            "label": "Copy Snippet",
                                                            "icon": "Copy",
                                                            "variant": "secondary",
                                                            "onClickAction": {
                                                                "type": "copy",
                                                                "text": "Hello from Dynamic Page Test!",
                                                                "message": "Copied test snippet",
                                                            },
                                                        },
                                                    },
                                                ],
                                            },
                                        ],
                                    },
                                    {
                                        "type": "Modal",
                                        "props": {
                                            "id": "test_modal",
                                            "title": "Test Modal Dialog",
                                        },
                                        "children": [
                                            {
                                                "type": "Text",
                                                "props": {
                                                    "content": "This is a focus-trapped modal triggered by open_modal."
                                                },
                                            },
                                            {
                                                "type": "Button",
                                                "props": {
                                                    "label": "Close",
                                                    "icon": "X",
                                                    "onClickAction": {
                                                        "type": "close_modal"
                                                    },
                                                },
                                            },
                                        ],
                                    },
                                    {
                                        "type": "Card",
                                        "props": {
                                            "title": "Iframe Integration",
                                            "icon": "ExternalLink",
                                        },
                                        "children": [
                                            {
                                                "type": "iframe",
                                                "props": {
                                                    "src": "https://bedrock-server-manager.readthedocs.io/en/latest/",
                                                    "title": "Docs Embed",
                                                    "height": "300px",
                                                },
                                            }
                                        ],
                                    },
                                ],
                            },
                            {
                                "type": "Tab",
                                "props": {"label": "Monitoring", "id": 3},
                                "children": [
                                    {
                                        "type": "Card",
                                        "props": {
                                            "title": "Grid, Charts & Live Logs",
                                            "icon": "Activity",
                                        },
                                        "children": [
                                            {
                                                "type": "Grid",
                                                "props": {"columns": 2, "gap": "12px"},
                                                "children": [
                                                    {
                                                        "type": "StatCard",
                                                        "props": {
                                                            "label": "CPU Usage",
                                                            "value": "45%",
                                                            "icon": "Cpu",
                                                            "trend": "up",
                                                        },
                                                    },
                                                    {
                                                        "type": "StatCard",
                                                        "props": {
                                                            "label": "Memory",
                                                            "value": "1.2 GB",
                                                            "icon": "Database",
                                                            "trend": "neutral",
                                                        },
                                                    },
                                                ],
                                            },
                                            {
                                                "type": "Chart",
                                                "props": {
                                                    "type": "area",
                                                    "height": 250,
                                                    "xAxisKey": "time",
                                                    "showLegend": True,
                                                    "data": [
                                                        {
                                                            "time": "10:00",
                                                            "cpu": 30,
                                                            "memory": 20,
                                                        },
                                                        {
                                                            "time": "10:05",
                                                            "cpu": 45,
                                                            "memory": 25,
                                                        },
                                                        {
                                                            "time": "10:10",
                                                            "cpu": 35,
                                                            "memory": 30,
                                                        },
                                                        {
                                                            "time": "10:15",
                                                            "cpu": 50,
                                                            "memory": 35,
                                                        },
                                                        {
                                                            "time": "10:20",
                                                            "cpu": 40,
                                                            "memory": 40,
                                                        },
                                                    ],
                                                    "series": [
                                                        {
                                                            "dataKey": "cpu",
                                                            "color": "#8884d8",
                                                            "name": "CPU",
                                                        },
                                                        {
                                                            "dataKey": "memory",
                                                            "color": "#82ca9d",
                                                            "name": "Memory",
                                                        },
                                                    ],
                                                },
                                            },
                                            {
                                                "type": "Text",
                                                "props": {
                                                    "content": "Log Stream",
                                                    "variant": "h3",
                                                },
                                            },
                                            {
                                                "type": "LogViewer",
                                                "props": {
                                                    "height": 150,
                                                    "socketTopic": "server_log:{server}",
                                                    "lines": [],
                                                },
                                            },
                                        ],
                                    }
                                ],
                            },
                        ],
                    },
                },
            )

        @self.router.post(
            "/submit",
            operation_id="dynamic_page_test_submit",
            summary="Echo Submit",
        )
        async def submit_test_form(
            request: Request,
            current_user: UserResponse = Security(
                require_permissions, scopes=self._http_scopes
            ),
        ):
            try:
                data = await request.json()
            except JSONDecodeError:
                data = {}

            return JSONResponse(
                headers={"Cache-Control": "no-store"},
                content={
                    "status": "success",
                    "message": f"Received: {len(data)} fields",
                    "data": data,
                },
            )

        @self.router.get(
            "/sample.txt",
            operation_id="dynamic_page_test_sample_download",
            summary="Download Sample Text",
        )
        async def download_sample(
            current_user: UserResponse = Security(
                require_permissions, scopes=self._http_scopes
            ),
        ):
            return PlainTextResponse(
                content="Sample file generated by Dynamic Page Test plugin.\n",
                headers={
                    "Cache-Control": "no-store",
                    "Content-Disposition": 'attachment; filename="bsm-sample.txt"',
                },
            )
