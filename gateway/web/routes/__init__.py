"""Page handlers, one module per area of the UI."""
from . import account, accounts, admin, audit, connections, dashboard, oauth, tokens

routes = [*account.routes, *accounts.routes, *dashboard.routes, *tokens.routes, *audit.routes,
          *connections.routes, *admin.routes, *oauth.routes]
