# Merges two Artsdata entities (duplicates) into one, the way the "Merge"
# action on an entity page in nebula does.
#
# This script holds no API call of its own. It calls nebula's
# MaintenanceController#merge_entity, so it always does whatever nebula
# currently does. Run it with nebula's `rails runner`:
#
#   cd ~/repos/culturecreates/nebula
#   bin/rails runner <path>/merge_entities.rb [--dry-run] <artsdata-uri> <other-artsdata-uri>
#
# --dry-run: print what the merge would change (which ID is kept, which is
#            deprecated, the triples added and removed); change nothing.
#
# Which of the two IDs is kept is decided by the Artsdata API (the one with
# the most incoming links), not by the order of the arguments.
#
# The publisher is https://github.com/<handle>#this, as in nebula. The handle
# comes from GITHUB_HANDLE, or else from `gh api user`.
#
# If nebula renames or reshapes the method used here, this script stops with
# an error instead of guessing: read app/controllers/maintenance_controller.rb
# and update the call below.

dry_run = !ARGV.delete("--dry-run").nil?
uris = ARGV
usage = "Usage: bin/rails runner merge_entities.rb [--dry-run] <artsdata-uri> <other-artsdata-uri>"
abort usage unless uris.length == 2
uris.each do |uri|
  abort "Not an Artsdata ID (http://kg.artsdata.ca/resource/K<n>-<n>): #{uri}" unless uri.match?(%r{\Ahttp://kg\.artsdata\.ca/resource/K\d+-\d+\z})
end
abort "The two URIs are the same." if uris.uniq.length == 1

needed = %i[merge_entity user_uri]
missing = needed.reject { |m| MaintenanceController.method_defined?(m) || MaintenanceController.private_method_defined?(m) }
unless missing.empty?
  abort "nebula's MaintenanceController no longer has #{missing.join(', ')}. " \
        "Read app/controllers/maintenance_controller.rb and update this script."
end

require "action_controller/test_case"

handle = ENV["GITHUB_HANDLE"].to_s.strip
handle = `gh api user -q .login 2>/dev/null`.strip if handle.empty?
abort "No GitHub handle: set GITHUB_HANDLE or sign in with gh." if handle.empty?

# Production endpoint, as in nebula's config/environments/production.rb.
Rails.application.config.artsdata_maintenance_endpoint = "https://api.artsdata.ca/maintenance"

# Call the action directly (skipping the web login and team filter) with a stand-in request.
controller = MaintenanceController.new
controller.request = ActionDispatch::TestRequest.create
controller.response = ActionDispatch::TestResponse.new
controller.request.session = ActionController::TestSession.new(handle: handle) # nebula builds the publisher URI from this
controller.params = ActionController::Parameters.new(uri: uris[0], other_uri: uris[1], dryrun: dry_run.to_s)

controller.merge_entity

status = controller.response.status
body = JSON.parse(controller.response.body) rescue { "message" => controller.response.body }
# Nebula returns HTML for its modal; print it as text.
text = ->(html) { ActionController::Base.helpers.strip_tags(html.to_s.gsub(/<(li|p|h4|h5)[^>]*>/, "\n")).gsub(/\n{2,}/, "\n").strip }

if status != 200
  puts "FAILED (#{status}): #{text.(body['message'])}"
  exit 1
elsif dry_run
  puts "DRY RUN as #{controller.send(:user_uri)}"
  puts text.(body["message"])
else
  puts controller.flash.notice.presence || "Merged into #{body['redirect_url']}"
end
